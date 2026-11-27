# Building `hermes-imark`: Technical & Architectural Report

**Date:** November 25, 2026  
**Target Repository:** `~/projects/hermes-imark` (`jeigrei/hermes-imark`)  
**Upstream Reference:** [`migsilva89/imark`](https://github.com/migsilva89/imark) (v0.8.0, MIT License)  
**Target Hermes Floor:** `>=0.23.0` (verified against local Hermes Agent `v0.23.3`)

---

## 1. Executive Summary

[**Imark**](https://github.com/migsilva89/imark) is an MIT-licensed native macOS Markdown reader (`Imark.app`) built around a compelling agent-review thesis: **"the file is the bridge."** Instead of storing annotations in an external database or a sidecar JSON file, Imark writes human comments directly into the `.md` file as structured HTML comments (`<!-- imark quote="…" by="…" at="…" -->`), ticks `- [ ]` task items in place, and coordinates agent review sessions (**Approve** vs. **Send Back**) through lightweight handshake files in `~/.imark/pending/`.

Imark ships with a Claude Code plugin (`plugin/`) providing `/imark:imark-review`, `/imark:imark-notes`, an `imark-comments` skill, and an opt-in `ExitPlanMode` gate. However, Claude Code is terminal-only, so it must shell out to macOS `Imark.app` in a separate OS window and block a synchronous Bash process for up to four hours.

**Hermes Desktop makes a much stronger integration possible.** Because Hermes Desktop has a contribution-driven multi-pane workspace (the same layout system used by its built-in Web Browser / Preview rail) *and* a unified Python + Desktop plugin package format, `hermes-imark` should be built as a **Unified Dual-Mode Hermes Plugin**:

1. **In-App Imark Frame (Default in Hermes Desktop — macOS, Linux, Windows):**  
   Registers a right-docked pane (`PANES_AREA`, `placement: 'right'`) beside the chat — behaving just like Hermes Desktop's web browser frame — hosting an adapted build of Imark's own MIT-licensed web renderer (`renderer/`) inside `<SandboxedFrame>`. Users highlight phrases, leave colored `<!-- imark … -->` notes in the `.md` file, tick task boxes, toggle source/preview, and click **Approve** or **Send Back** directly inside Hermes Desktop.
2. **Native `Imark.app` Bridge (Automatic CLI/TUI Fallback & One-Click Handoff on macOS):**  
   Implements the exact `~/.imark/pending/<nonce>.json` handshake and `open -a Imark` launcher so CLI/TUI users on macOS — or Desktop users clicking **"Open in Imark.app"** — can review in the native macOS app (`/Applications/Imark.app` is already installed on this machine). Because both surfaces read and write the exact same `<!-- imark … -->` blocks in the `.md` file, switching between the Hermes frame and `Imark.app` is lossless.
3. **Catalog-Publishable from Day One:**  
   Zero Python third-party dependencies, MIT-clean vendored renderer assets, strict `agent.file_safety` path guards, unattended/cron run protection, and clear differentiation from existing sidecar-based catalog plugins like `redline` (`hermes plugins doctor`, `hermes plugins validate`, and `validate_plugin_catalog.py` pass; rule-by-rule catalog compliance has not been certified).

---

## 2. Source-Level Analysis of Imark & Its Claude Code Plugin

Inspection of `migsilva89/imark` at `v0.8.0` (`plugin/`, `Sources/Imark/`, and `renderer/`) establishes the exact contracts `hermes-imark` must preserve for 100% ecosystem compatibility.

### 2.1 The In-File Comment Format (`Comments.swift` & `imark.mjs`)

Imark stores notes immediately after the Markdown block they belong to (with blank lines padded above and below so CommonMark parsers do not merge the HTML comment into an adjacent paragraph):

```markdown
Rows move in batches of 500, and the deadline is generous but workable.

<!-- imark quote="generous but workable" by="reviewer" at="2026-11-25T19:30:00Z" color="amber"
Workable with which team? Give a concrete headcount.
-->
```

| Attribute / Rule | Specification (from `Comments.swift`, `comments.js`, `imark.mjs`) |
|---|---|
| **Opening / Closing** | Opens on a line matching `^\s*<!--\s*imark\b` outside any closed CommonMark code fence (`` ``` `` or `~~~`); closes on `-->`. |
| **Attribute order** | Written in canonical order: `scope="file"` (only when whole-file; omitted for default `block`), `quote="…"`, `by="…"`, `at="<ISO-8601 UTC>"`, `nth="<N>"` (only when `> 1`), `color="amber\|green\|blue\|red"` (omitted for standard), `resolved="<YYYY-MM-DD>"` (appended when addressed). |
| **Escaping** | Attribute values escape `&` → `&amp;` and `"` → `&quot;`. Body text escapes `&` → `&amp;` and `-->` → `--&gt;`. Unescaping **must** decode `&amp;` last. |
| **File-scope notes** | `scope="file"` has no `quote=` and is inserted immediately after YAML frontmatter (`topOfBody`), or line 0 if no frontmatter exists. |
| **List / Table pieces** | Selecting or clicking `+` beside a `<li>`, `<td>`, or `<th>` quotes that item/cell (`pieceText`, excluding nested sublists) while placing the `<!-- imark … -->` block after the enclosing list/table so list continuity is never broken. |
| **Orphan detection** | `imark.mjs::flatten()` strips inline code backticks, links/images (`[text](url)` → `text`), `~~strike~~`, `**bold**`, `*italic*`, and word-boundary `_emph_`, collapses whitespace, and checks if `flatten(quote)` still exists in the non-comment prose. If missing, `orphan = true` (the agent must ask rather than guess). |
| **Resolution lifecycle** | Agents **never delete** user notes; acting on a note stamps `resolved="YYYY-MM-DD"` onto its opening `<!-- imark` line. Imark renders resolved notes faded and `imark notes` / `imark review` hides them unless `--all` is passed. |
| **Staleness & Atomicity** | Every file mutation checks `Stamp(size, mtime)` before writing to a sibling temp file and atomically replacing (`os.replace`), refusing with `fileChanged` if an external editor modified the file mid-review. |

### 2.2 The Review Handshake (`Review.swift` & `imark.mjs`)

1. **Request registration:** Before opening `<target.md>`, the agent writes `~/.imark/pending/<12-hex-nonce>.json` (`flag: 'wx'`):
   ```json
   {
     "file": "/abs/path/to/PLAN.md",
     "at": "2026-11-25T23:50:00.000Z",
     "by": "Hermes Agent"
   }
   ```
   Stale unanswered requests for the same `realpath(target)` are cleaned up first (`forgetEarlierRequests`), and abandoned files older than 48 hours matching `/^[0-9a-f]{12}(\.json|\.decision\.json|\.md)$/` are swept.
2. **Ephemeral documents:** Single `.md` files are reviewed **in place** (no copy). Multi-file reviews or raw plan strings get `~/.imark/pending/<12-hex>.md` with `imark: review` frontmatter plus a `## Decision` footer.
3. **Toolbar verdict vs. fallback verdict words:**
   - When `Imark.app` opens a file matching an active `~/.imark/pending/<nonce>.json` request, it renders **Approve** and **Send Back** capsule buttons in the window toolbar (`ReviewButton.swift`). Clicking either atomically writes `~/.imark/pending/<nonce>.decision.json`:
     ```json
     {
       "decision": "approve",
       "notes": 3,
       "at": "2026-11-25T23:54:12Z"
     }
     ```
     (`"approve"` or `"request-changes"`).
   - Fallback: commenting on the exact word `approve`/`approved` or `revise`/`revised` in a newly added note (`writtenSince(before, notes)`) also terminates the wait.
4. **Polling over `fs.watch`:** `imark.mjs` polls every `500 ms` because macOS `FSEvents`/`kqueue` watchers frequently miss atomic temp-file-rename saves.
5. **Structured agent feedback (`sendBackFeedback`):** On **Send Back**, the plugin returns an explicit 6-step directive instructing the agent to: (1) read every note and surrounding context, (2) reply to the user quoting each note (*on “X”*) **before** editing the file, (3) batch clarifying questions for ambiguous/conflicting/orphan notes, (4) push back explicitly if a note is mistaken, (5) stamp `resolved="<date>"` on addressed notes, and (6) re-run review after revising.

### 2.3 Why Imark's Renderer Can Run Inside a Hermes Frame

Inspecting `migsilva89/imark/renderer/` reveals a clean architectural split:

- **Already pure web code (`renderer/src/`, MIT):**
  - `shared/markdown.js` (`markdown-it` + GFM tables, `markdown-it-task-lists`, `markdown-it-footnote`, `markdown-it-deflist`, `markdown-it-mark`, `markdown-it-anchor`, YAML frontmatter card, wikilinks)
  - `math.js` (`KaTeX` with embedded `woff2` data-URL fonts) & `shared/diagrams.js` + `zoom.js` (`Mermaid` + interactive pan/zoom modal)
  - `comments.js` (`extractComments`, `attachComments`, `wrapQuote` DOM-range underlining across inline spans, margin `.note-dot` & floating `.note-card`, `setReviewing` show-all-in-place mode, `stepNote`, `buildNoteRail`, `toVisibleText`)
  - `main.js` (tapering H1–H3 outline `.rail`, smooth `glideTo`, in-page `find`/`findStep`, `keepingPlace` resize/zoom anchor, `window.imark` controller API)
  - `editor/` (CodeMirror 6 source & experimental Live Preview editor)
- **What `Sources/Imark/*.swift` provides on top of `WKWebView`:**
  - Sending `window.imark.render(markdownSource, options)` and serving relative local images (`imark://file/...`)
  - Receiving ~10 `window.webkit.messageHandlers.imark.postMessage(payload)` events:
    - `selection` / `selectionCleared` / `plusClick` → `SelectionPopover.swift` (comment text + 5 color swatches) → `Comments.insert(...)`
    - `editNote` / `deleteNote` → `Comments.update(...)` / `Comments.remove(...)`
    - `task` (`{ line, checked }`) → `Comments.setTask(...)`
    - `toc` (`{ items }`), `comments` (`{ count, reviewing, items }`), `find` (`{ count, index }`)
    - `openLocal` / `openWiki` / `openExternal`
  - Window toolbar chrome: **Approve** / **Send Back**, Reading/Editing toggle, Show All Comments, Undo (`UndoStack` of 10 snapshots).

Replacing `window.webkit?.messageHandlers?.imark?.postMessage` with a 20-line `window.parent.postMessage` adapter lets **the exact same Imark rendering and comment-anchoring engine** run inside a Hermes Desktop pane, with the toolbar and selection popover rendered in HTML/React and file surgery handled by Python!

---

## 3. Architectural Options & Recommendation

| Dimension | Option A: Native `Imark.app` Wrapper Only | Option B: Embedded Desktop Frame Only | **Option C (Recommended): Unified Dual-Mode (`Frame` + `Imark.app`)** |
|---|---|---|---|
| **Separate frame inside Hermes Desktop ("like web browser")** | No — opens separate macOS `NSWindow` outside Electron | **Yes** — docked right-rail pane (`PANES_AREA`) beside chat | **Yes** — docked right-rail pane beside chat + optional pop-out to `Imark.app` |
| **Works on macOS CLI / TUI (`hermes`)** | Yes (via `Imark.app`) | Notes/resolve only; no GUI review window | **Yes** — auto-falls back to `Imark.app` when no Desktop client is attached |
| **Cross-platform (Linux / Windows / Web)** | No (macOS 14+ & `Imark.app` required) | **Yes** | **Yes** — Desktop frame works everywhere; `Imark.app` enhances macOS |
| **100% `<!-- imark … -->` file compatibility** | Yes | Yes | **Yes** — identical parser/writer; edit in Hermes frame or Finder Quick Look / `Imark.app` interchangeably |
| **Catalog publishability** | Narrow (`platforms: [macos]`, external binary required) | Broad (`platforms: [macos, linux, windows]`) | **Broadest** — works standalone out of the box on all Desktop platforms |

**Recommendation:** Build **Option C** as a single unified Hermes plugin repository (`~/projects/hermes-imark`), structured so **Phase 1** delivers the shared Python comment/handshake core + local `Imark.app` workflow immediately, and **Phase 2** layers on the embedded Hermes Desktop Imark Frame using the same Python backend.

---

## 4. Detailed Technical Design

### 4.1 Unified Plugin Package Layout

Hermes supports shipping agent tools/hooks/skills, backend REST routes, and a native Desktop UI plugin in **one folder**:

```text
~/projects/hermes-imark/
├── plugin.yaml                      # Manifest v2: tools, hooks, config_schema, requires_hermes
├── __init__.py                      # register(ctx): tools, slash commands, hooks, skill, RPC
├── core/
│   ├── __init__.py
│   ├── comments.py                  # Exact port of Comments.swift + imark.mjs (parse, insert, update, remove, resolve, task, Stamp, Undo)
│   ├── handshake.py                 # ~/.imark/pending/ + plugin_data_dir("imark") review coordinator
│   └── safety.py                    # .md extension check + agent.file_safety read/write guards
├── tools.py                         # Handlers: imark_open, imark_review, imark_notes, imark_resolve
├── schemas.py                       # LLM-facing JSON schemas
├── dashboard/
│   ├── manifest.json                # { "name": "imark", "api": "plugin_api.py" }
│   └── plugin_api.py                # FastAPI APIRouter mounted at /api/plugins/imark/*
├── desktop/
│   └── plugin.js                    # Uncompiled ESM (@hermes/plugin-sdk + react/jsx-runtime)
├── skills/
│   └── imark-comments/
│       └── SKILL.md                 # Adapted Imark workflow & ::imark directive instructions
├── renderer-src/                    # Upstream MIT renderer/src + Hermes postMessage bridge shim
│   ├── build.mjs                    # Builds static bundle into assets/renderer/ (dev/release step)
│   └── ...
├── assets/
│   └── renderer/                    # Readable bundled HTML/JS/CSS served by plugin_api.py
└── tests/
    ├── test_comments_parity.py      # Byte-for-byte parity tests against Imark testdata/
    ├── test_handshake.py
    ├── test_plugin_api.py
    └── desktop.test.cjs
```

> **Important Hermes Packaging Constraint (`desktop-plugin-sdk.md` § "One package, both SDKs"):**  
> The installed plugin tree must contain **no internal symlinks** and stay **under 64 MB** (Imark's full renderer + Mermaid + KaTeX `woff2` bundle is ~5.3 MB — well under the 64 MB limit). During local development, symlinking the *outer* repo (`ln -s ~/projects/hermes-imark ~/.hermes/plugins/imark`) is explicitly supported by Hermes Desktop: it marks `.hermes-package.json` as `"linked": true` and hot-reloads `desktop/plugin.js` on every save.

---

### 4.2 Feature Mapping: Claude Code Plugin → Hermes Plugin

| Claude Code (`migsilva89/imark/plugin`) | `hermes-imark` Equivalent | Surface(s) |
|---|---|---|
| `/imark:imark-review <file.md> [--no-wait]` | `/imark-review <file.md> [--app\|--pane] [--wait]` + `imark_review` tool | Desktop, CLI, TUI |
| `/imark:imark-notes <file.md> [--all] [--json]` | `/imark-notes <file.md> [--all]` + `imark_notes` tool | Desktop, CLI, TUI, Gateway |
| *(manual LLM `Edit` of `<!-- imark` line)* | `imark_resolve` tool (atomic `Stamp`-checked `resolved="YYYY-MM-DD"` writer) | All agent turns |
| `imark <file.md>` (open reader) | `/imark <file.md>` + `imark_open` tool | Desktop frame & `Imark.app` |
| `skills/imark-comments/SKILL.md` | `ctx.register_skill("imark-comments", ...)` (`skill_view("imark:imark-comments")`) | All agent turns |
| `IMARK_PLAN_REVIEW=1` (`ExitPlanMode` hook) | `plan_review_gate` setting + `pre_tool_call` / skill convention + Kanban review integration (see §4.5) | Desktop, CLI, TUI |
| *(none — external OS window only)* | **Docked Imark Pane** (`PANES_AREA`, `placement: 'right'`) + inline `::imark{file="…"}` chat card (`TRANSCRIPT_DIRECTIVE_AREA`) + Status Bar badge | Hermes Desktop |

---

### 4.3 Designing the Separate Imark Frame in Hermes Desktop

In Hermes Desktop, the built-in Web Browser / Preview rail sits on the right side of the workspace thread. `desktop/plugin.js` should integrate using four SDK contribution areas:

1. **Right-Docked Pane (`PANES_AREA`):**
   ```javascript
   ctx.register({
     id: 'reader',
     area: PANES_AREA,
     title: 'Imark',
     data: { placement: 'right', width: '540px' },
     render: () => jsx(ImarkPane, { ctx })
   })
   ```
   - Stacks cleanly as a tab in the right rail alongside Browser / Preview / Files, or can be dragged by the user to split side-by-side.
   - **Native Toolbar (React + Hermes UI Kit using `var(--ui-*)` theme tokens):**
     - File selector / breadcrumb + dirty/live-reload indicator (`StatusDot`)
     - When a review is active on the open document: prominent **Approve** and **Send Back** buttons (mirroring `ReviewButton.swift`), plus note counter badge
     - Reader controls: **Eye / Pencil** mode toggle (Reading vs. Markdown source edit), **Show All Notes** toggle (`setReviewing`), **Prev / Next Note** (`stepNote`), **Outline** popover (`toc` items), Find bar, and (on macOS when `Imark.app` is detected) an **"Open in Imark.app"** button.
2. **Sandboxed Imark Renderer (`<SandboxedFrame>` from `@hermes/plugin-sdk`):**
   - **Why `<SandboxedFrame>` is critical:** Catalog Rule 8 (`desktop surface` check) forbids raw `<webview>` elements, forbids `eval`/`import()` of non-SDK modules in `desktop/plugin.js`, and requires host chrome to use `var(--ui-*)` tokens. Hosting Imark's `renderer/` inside `<SandboxedFrame src={guestDataUrl} title="Imark Document" sandbox="allow-scripts" />` gives Imark's `style.css`, KaTeX, Mermaid, DOM `Range.surroundContents` (`wrapQuote`), and scroll/rail geometry their own isolated `document`/`window` with an opaque security origin.
   - **Why `data:text/html;base64,…` + `postMessage` beats raw iframe URL navigation:** Gateway REST endpoints (`/api/plugins/imark/*`) require profile-scoped authentication headers minted by Desktop's main process (`ctx.rest`), which an opaque-origin `<iframe>` cannot attach on subresource fetches. Having `desktop/plugin.js` fetch the renderer HTML shell once via `ctx.rest('/renderer-shell')`, mount it via `data:text/html;base64,…`, and pass the Markdown source, theme (`light`/`dark` from `useTheme().resolvedMode`), and resolved local image data URLs via `frameRef.current.contentWindow.postMessage(...)` works identically on local Desktop, remote SSH gateways, and Webapp tabs.
   - **In-Frame Selection Comment Popover:** A lightweight HTML popover added to the guest shim listens for Imark's existing `selectionInfo()` and margin `+` (`plusClick`) events, displays the 5 Imark color swatches (`standard`, `amber`, `green`, `blue`, `red`) + comment textarea (`↵` to save, `Esc` to cancel), and posts `{ type: 'imark:insertComment', quote, body, color, afterLine, occurrence, scope }` up to `desktop/plugin.js` → `ctx.rest('/comment/insert', { method: 'POST', ... })`.
3. **Inline Transcript Directive (`TRANSCRIPT_DIRECTIVE_AREA`):**
   - Registers `::imark{file="PLAN.md"}` so when Hermes opens or delivers a Markdown spec/plan, it can emit `::imark{file="PLAN.md"}` on its own line to render a native interactive card right in the chat stream showing file name, active/resolved note counts, **[Open in Imark Frame]**, and **[Open in Imark.app]**.
4. **Live Reload (`post_tool_call` + `broadcast_plugin_event`):**
   - Whenever Hermes modifies an `.md` file via `write_file` or `patch` (or an external editor saves on disk, detected by `plugin_api.py` stat polling / `ctx.socket`), `broadcast_plugin_event("imark", "file.changed", {"path": abs_path})` pushes a gateway event.
   - `desktop/plugin.js` listens via `ctx.onEvent('plugin.imark.file.changed', ...)` and re-renders preserving scroll line (`topLine()` / `scrollToLine()`), while **holding live reload still** whenever the user is actively typing a comment or has unsaved source edits (matching `Imark.app`'s exact safety invariant).

---

### 4.4 Solving the Blocking Review Timeout Problem in Hermes

This is the single most important runtime difference between Claude Code and Hermes:

- **The Constraint Found in Hermes Core (`agent/tool_executor.py`):**  
  Claude Code lets `imark review` block a shell call for 96 hours (`timeout: 345600`). In Hermes, `agent/tool_executor.py` enforces `_DEFAULT_CONCURRENT_TOOL_TIMEOUT_S = 420.0` seconds (7 minutes) on both concurrent and sequential native plugin tool calls (`_resolve_sequential_tool_timeout()`). While `tools.registry.registry.register()` supports a per-tool `deadline_floor` callback, `PluginContext.register_tool()` (`hermes_cli/plugins_context.py:272`) does not currently expose `deadline_floor` (and Catalog Rule 9 forbids monkey-patching `registry` directly).

- **The Solution — Dual Delivery Modes (`async_turn` + `blocking`):**

  1. **Mode 1: Non-Blocking Turn Handoff (`wait=False`, Recommended Default on Hermes Desktop):**
     - Agent calls `imark_review(path="PLAN.md")`.
     - The tool registers the review request (both in `plugin_data_dir("imark")/reviews.json` with `session_id`/`conversation_id` and in `~/.imark/pending/<nonce>.json`), broadcasts `plugin.imark.review.opened` so the Desktop right-hand Imark Frame opens immediately on `PLAN.md` with **Approve** and **Send Back** armed, and returns:
       ```json
       {
         "ok": true,
         "status": "awaiting_reviewer",
         "file": "/abs/path/PLAN.md",
         "instruction": "The document is open in the Imark review frame with Approve and Send Back buttons. Briefly tell the user what to look for and END YOUR TURN now; their click on Approve or Send Back will automatically submit the review decision and all inline notes as the next turn."
       }
       ```
     - **Zero timeout ceiling:** Whether the user takes 30 seconds or 3 hours to annotate, no worker thread is held open and the chat remains scrollable.
     - **Automatic Wake on Decision:** When the user clicks **Approve** or **Send Back** in the Imark Desktop Frame:
       - `desktop/plugin.js` calls `POST /api/plugins/imark/review/decide` (which cleans up `~/.imark/pending/<nonce>.*` and formats the exact `APPROVED` or `sendBackFeedback` + `formatNotes` payload), and
       - Calls **`host.composer.submit(reviewSessionId, formattedFeedbackPrompt)`** (public `@hermes/plugin-sdk` API, session-targeted so even side-by-side split chats route to the right conversation with zero extra config!).
       - *(If the user instead clicked Approve/Send Back inside native macOS `Imark.app`, `desktop/plugin.js` detects `<nonce>.decision.json` via the backend event stream and triggers the exact same `host.composer.submit` wake — or in CLI/TUI mode, `ctx.inject_message` wakes the REPL!)*

  2. **Mode 2: Synchronous Blocking (`wait=True`, CLI / TUI Parity):**
     - When `wait=True` (or when invoked in CLI/TUI without Desktop attached), `imark_review` polls `~/.imark/pending/<nonce>.decision.json` and file `Stamp` every `500 ms` up to `min(timeout_s, 390)` seconds (safely inside Hermes's default `420 s` ceiling so the tool returns a clean `"status": "pending"` message rather than an ugly executor timeout if the user needs longer, or longer when the user sets `timeouts.tools.sequential_call: 14400` in `config.yaml`).
     - *(Optional upstream improvement: a tiny 4-line PR to `NousResearch/hermes-agent` forwarding `deadline_floor` through `PluginContext.register_tool()` would allow `wait=True` to run unbounded just like `delegate_task`.)*

  3. **Mode 3: Unattended / Cron / Messaging Safety Gate (Catalog Rule 12):**
     - Before opening any UI or waiting, `imark_review` checks `ctx.current_cron_execution()` and `ctx.session_surface()`. Under cron, subagents, or remote messaging platforms (`telegram`, `discord`, `slack`, etc.) where nobody can see the local Desktop frame or `Imark.app`, it immediately returns `{"ok": false, "error": "interactive_surface_required", "message": "..."}` instead of hanging the session.

---

### 4.5 Emulating `IMARK_PLAN_REVIEW` (Plan-Mode Gate) in Hermes

In Claude Code, leaving plan mode triggers a single `PermissionRequest` event on the `ExitPlanMode` tool. Hermes does not have a monolithic `ExitPlanMode` tool; instead, planning happens via conversational plans, skills (e.g. `spike`, planning skills), or Kanban `review` cards. `hermes-imark` can support automatic plan review cleanly via two opt-in settings in `config_schema`:

1. **`auto_open_markdown_plans: bool` (default `false`):**  
   A `post_tool_call` observer watches `write_file` on files matching configurable plan patterns (`*PLAN*.md`, `*SPEC*.md`, `*RFC*.md`, `docs/plans/*.md`) and automatically opens them in the Imark Frame (`broadcast_plugin_event("imark", "file.opened", ...)`).
2. **Bundled `imark-comments` Skill + Optional `pre_llm_call` Hint:**  
   When `plan_review_mode: true` is enabled in plugin settings, a tiny (~45-token) `pre_llm_call` context line instructs the agent to write proposed implementation plans to a Markdown file and call `imark_review` before executing code edits.

---

### 4.6 Python Tool & API Specifications

#### Agent Tools (`provides_tools`)

1. **`imark_open(path: str, target: "auto" | "pane" | "app" = "auto", line: int | None = None)`**
   - Validates `path` is `.md`/`.markdown` and passes `agent.file_safety.get_read_block_error(abs_path)`.
   - Opens in the Hermes Desktop Imark Frame (`target="pane"` or `"auto"` on Desktop) or `/Applications/Imark.app` (`target="app"` or CLI/TUI on macOS).
2. **`imark_review(paths: list[str] | None = None, content: str | None = None, title: str | None = None, wait: bool = False, target: "auto" | "pane" | "app" = "auto", timeout_s: int = 360)`**
   - Single `.md` file → in-place review; multiple `.md` files or `content` string → ephemeral `~/.imark/pending/<nonce>.md`.
   - Registers pending handshake, opens target viewer with **Approve** / **Send Back**, and either hands off asynchronously (`wait=False`) or blocks (`wait=True`).
3. **`imark_notes(path: str, include_resolved: bool = False, format: "markdown" | "json" = "markdown")`**
   - Pure-Python port of `imark.mjs::parseNotes` + `formatNotes`. Returns active notes (plus count of hidden resolved notes), with `quote`, `by`, `at`, `nth`, `color`, `scope`, `line`, `heading`, `anchor`, and `orphan`.
4. **`imark_resolve(path: str, lines: list[int] | None = None, quotes: list[str] | None = None, date: str | None = None)`**
   - Atomically stamps `resolved="<YYYY-MM-DD>"` onto matching `<!-- imark` opening lines using `Stamp` verification and atomic rename — eliminating LLM edit typos inside HTML comment headers.

#### Backend FastAPI Routes (`dashboard/plugin_api.py` → `/api/plugins/imark/*`)

- `GET  /health` — plugin status, platform, whether `/Applications/Imark.app` is installed (`pt.miguelsilva.imark` bundle check).
- `GET  /renderer-shell` — serves the bundled HTML/CSS/JS string for `<SandboxedFrame>`.
- `POST /doc/read` — validates `.md` path via `agent.file_safety`, returns `{ content, stamp: { size, mtime_ns }, notes, activeReview, localImages }`.
- `POST /doc/save` — saves source edits with `Stamp` check + 10-slot per-file undo snapshot in memory/plugin-data.
- `POST /comment/insert` | `/comment/update` | `/comment/remove` | `/comment/resolve` — exact `Comments.swift` mutations with `Stamp` check.
- `POST /task/toggle` — exact `Comments.setTask(line, checked)` mutation.
- `POST /doc/undo` — pops last snapshot from per-file undo stack (with `Stamp` check so external edits are never clobbered).
- `POST /review/decide` — records `"approve"` or `"request-changes"`, writes/cleans `~/.imark/pending/<nonce>.decision.json`, returns formatted agent prompt for `host.composer.submit`.
- `POST /app/open` — launches `/Applications/Imark.app` on macOS via `subprocess.run(["/usr/bin/open", "-a", "Imark", abs_path])` (shell-free argv).

---

## 5. Publishing & Hermes Plugin Catalog Compliance Audit

To make `hermes-imark` publishable to the official [Hermes Plugin Catalog](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/catalog-submission) (`NousResearch/hermes-agent/plugin-catalog/imark.yaml`), every admission rule was checked against the design:

### 5.1 Differentiation Under Catalog Rule 16 ("One Listing Per Plugin Lineage")

A catalog search revealed two related community plugins already listed:
- **`redline`** (`silentpr0/hermes-redline`): Docked Markdown/code review pane that stores annotations in a proprietary `<file>.redline.json` sidecar and injects `::redline` via `transform_llm_output`.
- **`mock-review`** (`apelabs-dev/hermes-mock-review`): Hosted multi-user board server for UI HTML mockups and `decisions.json` plans.

`hermes-imark` clearly satisfies **Rule 16** as a distinct architecture and ecosystem integration:
1. **Zero sidecars — standard Imark in-file `<!-- imark … -->` persistence:** Annotations live inside the `.md` document itself, surviving `git commit`, email, Obsidian, VS Code, and GitHub rendering, with `resolved="<date>"` audit trails across rounds.
2. **Bidirectional native `Imark.app` & cross-agent interoperability:** Interoperates directly with `migsilva89/imark` (`Imark.app`, Finder Quick Look, `imark` CLI, Claude Code, and Codex) via `~/.imark/pending/` and identical comment escaping/anchoring rules.
3. **Hardened path safety:** Unlike `redline` (whose catalog disclosure notes it can display `config.yaml` or `auth.json` if opened), `hermes-imark` restricts strictly to `.md`/`.markdown` files and enforces `agent.file_safety.get_read_block_error` / `get_write_denied_error`.

### 5.2 Checklist Against Catalog Admission Rules (Rules 1–20)

| Rule | Requirement | How `hermes-imark` Complies |
|---|---|---|
| **Rules 1, 2, 4, 5** | Public GitHub repo (`jeigrei/hermes-imark`), 40-char commit SHA pin, owner-submitted PR | Standard standalone GitHub repository; pin exact 40-hex SHA on release. |
| **Rule 3** | No self-updating code | Zero update-check or remote code-fetch logic anywhere in Python or JS. |
| **Rule 6** | Declared capabilities match `register(ctx)` | `provides_tools: [imark_open, imark_review, imark_notes, imark_resolve]`, `provides_hooks: [post_tool_call]` (plus `pre_llm_call` only if registered) verified with `hermes plugins validate --install-deps` and `hermes plugins doctor . --ci`. |
| **Rule 7** | Security scanner clean | No `shell=True`, no `eval()`, no dynamic code execution; `open -a Imark` invoked as fixed list argv `["/usr/bin/open", "-a", "Imark", abs_path]`. |
| **Rule 8** | Desktop SDK surface only | `desktop/plugin.js` imports **only** `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime`; uses `jsx()`/`jsxs()` (no JSX); uses `var(--ui-*)` tokens on host chrome; embeds renderer via `<SandboxedFrame>` (no `<webview>`, no DOM queries against `[data-slot]`). |
| **Rule 9** | Public Python imports only | Uses only allowlisted modules from `hermes_cli/data/plugin_api.json`: `hermes_constants.get_hermes_home`, `hermes_cli.config.load_config_readonly`, `hermes_cli.plugin_events.broadcast_plugin_event`, `plugins.plugin_storage.plugin_data_dir`, `agent.runtime_cwd.resolve_agent_cwd`, `agent.file_safety.{get_read_block_error,get_write_denied_error}`. Zero core monkey-patching. |
| **Rule 10** | Dependency bounds | **Zero external PyPI dependencies** (`dependencies = []` — Python stdlib + Hermes's FastAPI for `plugin_api.py`). No PM resolution friction on any user machine. |
| **Rule 11** | Credentials via Hermes only | Needs **zero credentials / API keys** (`requires_env: []`). Never reads `.env` or `auth.json`. |
| **Rule 12** | Approvals & unattended runs respected | Checks `ctx.current_cron_execution()` and `ctx.session_surface()`; fails fast and cleanly under cron, subagents, or headless messaging runs. |
| **Rule 13** | Full disclosure in README & catalog YAML | Discloses `.md` file reads/writes (atomic `<!-- imark … -->` comments & task ticks), `~/.imark/pending/` handshake files, optional `/usr/bin/open -a Imark` on macOS, and `host.composer.submit` turn submission on Approve/Send Back. |
| **Rule 14** | Truthful SemVer `requires_hermes` | Set `requires_hermes: ">=0.23.0"` in both `plugin.yaml` and `plugin-catalog/imark.yaml`. |
| **Rule 17** | No unscannable binaries | Ships zero Mach-O/WASM/`.pyc` binaries. Bundled JS/CSS in `assets/renderer/` is built with `minify: false` (readable JS + `THIRD-PARTY.md` + `renderer-src/build.mjs`) so human reviewers and the catalog scanner can inspect every line. |
| **MIT License** | Third-party attribution | Preserves `migsilva89/imark` MIT copyright notice + generated `THIRD-PARTY.md` for `markdown-it`, `KaTeX`, `Mermaid`, and `highlight.js`. |

### 5.3 Draft `plugin.yaml` & Catalog Entry

**`plugin.yaml`:**
```yaml
name: imark
version: "0.1.0"
manifest_version: 2
api_version: 1
requires_hermes: ">=0.23.0"
license: MIT
author: Grayson Cupit
homepage: https://github.com/jeigrei/hermes-imark
description: "Review and annotate Markdown plans, specs, and docs in a docked Imark frame or macOS Imark.app — inline <!-- imark --> notes live inside the .md file."
tags: [markdown, review, annotations, imark, desktop-panel, plans]
provides_tools:
  - imark_open
  - imark_review
  - imark_notes
  - imark_resolve
provides_hooks:
  - post_tool_call
config_schema:
  default_target:
    type: str
    choices: [auto, pane, app]
    default: auto
    label: "Default viewer"
    description: "Open Markdown reviews in the Hermes Desktop Imark pane, macOS Imark.app, or auto (Desktop pane when attached, Imark.app on macOS CLI/TUI)."
  author_name:
    type: str
    default: ""
    label: "Author name (by=)"
    description: "Name written to the by= attribute of new <!-- imark --> comments (defaults to OS username)."
  auto_open_plans:
    type: bool
    default: false
    label: "Auto-open written plan/spec .md files"
    description: "Automatically open newly written *PLAN*.md / *SPEC*.md / *RFC*.md files in the Imark pane."
```

**One-click install link (for README):**
```markdown
[Install in Hermes Desktop](hermes://plugin/install?repo=jeigrei/hermes-imark&enable=1)
```

---

## 6. Phased Implementation Plan

### Phase 1: Python Core, Native `Imark.app` Bridge & Parity Tests (~1–2 Days)
1. **Scaffold `~/projects/hermes-imark`** with `plugin.yaml`, `__init__.py`, `schemas.py`, `tools.py`, `core/comments.py`, `core/handshake.py`, `core/safety.py`, and `skills/imark-comments/SKILL.md`.
2. **Port `Comments.swift` + `imark.mjs` to `core/comments.py`:**
   - Implement fence-aware `parse_notes()`, `flatten()` orphan detection, `format_notes()`, `insert_note()`, `update_note()`, `remove_note()`, `resolve_notes()`, `set_task()`, `Stamp` staleness checks, and atomic temp-file writes.
   - Verify byte-for-byte escaping and edge-case parity against `migsilva89/imark/testdata/` (`comments.md`, `everything.md`, nested lists, CRLF preservation, code fences containing `<!-- imark` examples).
3. **Implement `~/.imark/pending/` handshake & local `Imark.app` workflow:**
   - Wire `imark_open`, `imark_review`, `imark_notes`, `imark_resolve` tools and `/imark`, `/imark-review`, `/imark-notes` slash commands.
   - Test live round-trip on this Mac against `/Applications/Imark.app` (both **Approve** and **Send Back**, plus `imark_resolve` fading resolved notes in `Imark.app`).

### Phase 2: Hermes Desktop Imark Frame ("Separate Frame Like Web Browser") (~2–3 Days)
1. **Adapt Imark's `renderer/` (`renderer-src/`):**
   - Vendor `migsilva89/imark/renderer/src` (reading view + rails + KaTeX + Mermaid + comments) with MIT attribution.
   - Replace the `window.webkit.messageHandlers.imark` transport with a `window.parent.postMessage` shim and add an in-page selection comment popover (text + 5 color swatches + `⌘Enter`/`Enter` submit).
   - Build unminified readable assets into `assets/renderer/` via esbuild.
2. **Build `dashboard/plugin_api.py` & `desktop/plugin.js`:**
   - Mount `/api/plugins/imark/*` endpoints for reading/saving `.md`, atomic comment CRUD, task toggling, undo, and review decisions.
   - Register the right-docked `Imark` pane (`PANES_AREA`), `::imark{file="…"}` inline chat card (`TRANSCRIPT_DIRECTIVE_AREA`), `⌘K` palette commands, status-bar review indicator, and `host.composer.submit` wake-on-decision flow.
   - Wire `post_tool_call` → `broadcast_plugin_event("imark", "file.changed", ...)` for <300ms live reload on agent edits.
3. **Symlink & Live QA in Hermes Desktop:**
   - Link `ln -s ~/projects/hermes-imark ~/.hermes/plugins/imark`, enable in `hermes plugins enable imark` and **Capabilities → Plugins**, and test side-by-side annotation, task ticking, Approve/Send Back wake, and dual editing with `Imark.app`.

### Phase 3: Polish, Source Editor & Catalog Publication (~1–2 Days)
1. **Add Eye/Pencil Markdown Editor toggle** (plain source editor in Phase 2/3a; optional CodeMirror 6 Live Preview from Imark v0.8.0 in 3b) and local relative image data-URL resolution.
2. **Run Catalog CI Gate Locally:**
   - `hermes plugins doctor ~/projects/hermes-imark --ci`
   - `hermes plugins validate ~/projects/hermes-imark --install-deps`
3. **Publish & Upstream PRs:**
   - Push `jeigrei/hermes-imark` with screenshots and Rule 13 disclosure, then open `plugin-catalog/imark.yaml` PR to `NousResearch/hermes-agent`.
   - *(Optional bonus PR to `migsilva89/imark`)*: Add a 1-line entry for Hermes (`Agent(name: "Hermes Agent", home: ".hermes", skills: ".hermes/skills", commands: nil)`) in `Sources/Imark/AgentSetup.swift` so standalone `Imark.app` users also see Hermes natively in `imark skills`.

---

## 7. Key Risks & Mitigations

1. **7-Minute Executor Deadline on Blocking Waits (`420 s`):**  
   *Mitigation:* Default Hermes Desktop reviews to **non-blocking turn handoff** (`wait=False` + `host.composer.submit` wake on Approve/Send Back), eliminating timeouts completely while keeping `wait=True` bounded and safe for CLI/TUI.
2. **Concurrent Edits Between Agent, User Frame, and External Editors:**  
   *Mitigation:* Enforce Imark's exact `Stamp(size, mtime_ns)` optimistic concurrency lock on every comment/task/save endpoint, pause live reload while the comment popover or editor is dirty, and keep a 10-deep snapshot undo ring per file.
3. **Opaque-Origin Iframe Asset Loading in `<SandboxedFrame>`:**  
   *Mitigation:* Bundle KaTeX `woff2` fonts inline as `data:` URLs (matching Imark's `build.mjs`), inline CSS/JS into the `/renderer-shell` payload, and resolve relative Markdown images to `data:` URLs via `plugin_api.py` (capped and guarded by `agent.file_safety`).
4. **Catalog Scanner & Review Rejection (`desktop surface` / `unscannable binary`):**  
   *Mitigation:* Keep `desktop/plugin.js` pure uncompiled ESM with only `@hermes/plugin-sdk` + `react` imports, ship unminified readable renderer JS bundles alongside `renderer-src/` + `THIRD-PARTY.md`, and ship zero native binaries.
