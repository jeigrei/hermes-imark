# hermes-imark

Review and annotate Markdown plans, specs, and docs in a docked Hermes Desktop Imark pane or macOS `Imark.app` — inline `<!-- imark -->` notes live directly inside the `.md` / `.markdown` file.

**Early beta:** tested on macOS; Linux is untested and Windows is unsupported. See [known issues](KNOWN_ISSUES.md), including the CLI review slash-command workaround and the need to retry review delivery when its originating chat is not visible.

## Installation

**Pre-release status:** the repository URL below is not public yet. In testing with Hermes v0.23.3, installing this plugin directly from a Git source was blocked by the community-source security scanner's `CAUTION` verdict on bundled files. The catalog validator passes with warnings, but that does not mean direct installation succeeds. The findings must be reviewed before distribution; do not bypass a security warning without understanding it.

After publication, the intended Hermes Desktop deep link is:

`hermes://plugin/install?repo=jeigrei/hermes-imark&enable=1`

Or from the Hermes CLI:

```sh
hermes plugins install https://github.com/jeigrei/hermes-imark
hermes plugins enable imark
```

Requires Hermes Agent `>=0.23.0` and a supported CPython 3.14 host (`>=3.14,<3.15` tested; see [DEVELOPMENT.md](DEVELOPMENT.md)). No external PyPI runtime dependencies are declared; the plugin uses Python's standard library plus the host FastAPI runtime and Hermes's public `agent.file_safety` guards. In Hermes Desktop, also enable the Desktop/UI half in **Capabilities → Plugins** (rescan if needed).

## In-file format vs. sidecar products

`hermes-imark` stores annotations **in-file** as standard HTML comments (`<!-- imark ... -->`) inside the Markdown document itself. By contrast:

- **`redline`** writes a `<file><ext>.redline.json` sidecar file beside the reviewed file.
- **`annotary`** stores review data under `$HERMES_ROOT/annotary/` behind a downloaded local `annotary` server binary.

Because `hermes-imark` keeps notes inline in the `.md` / `.markdown` file, moving, committing, or sharing the document carries its review notes with it, and any plain Markdown tool ignores the HTML comments cleanly.

The only files written outside the target Markdown document are transient review-handshake records in `~/.imark/pending` (overridable via `IMARK_PENDING_DIR`) used to coordinate asynchronous review decisions between the viewer and the agent session.

## Capabilities

- **Tools** (`toolset: imark`):
  - `imark_open(path, target="auto", line?)` — open a `.md` / `.markdown` file in the Desktop pane or macOS `Imark.app`, optionally scrolling to a 1-based line number.
  - `imark_review(paths?, content?, title?, wait=false, target="auto", timeout_s=360)` — start a human review session with **Approve** and **Send Back** actions. Pass `paths` (one `.md` / `.markdown` file reviewed in place, or multiple files combined into an ephemeral review document) or raw Markdown `content` (mutually exclusive with `paths`). On Hermes Desktop, `wait` defaults to `false` for non-blocking async handoff; on CLI/TUI, `imark_review` performs a bounded synchronous wait (max `390s`). Decisions are made by the human in the viewer; the tool itself has no `approve`, `request_changes`, or `dismiss` parameters.
  - `imark_notes(path, include_resolved=false, format="markdown"|"json")` — read and parse inline `<!-- imark ... -->` notes in a Markdown file, including quote, author, line number, section heading, and orphan status.
  - `imark_resolve(path, lines?, quotes?, date?)` — atomically stamp `resolved="YYYY-MM-DD"` onto matching `<!-- imark ... -->` opening lines (never deletes user notes).
- **Pane-only / API mutations** (`dashboard/plugin_api.py`, not exposed as LLM tools):
  - From the docked Desktop pane, users can insert, update, remove, and resolve/unresolve `<!-- imark -->` comments, toggle task checkboxes, and undo the last document mutation.
- **Slash commands**: `/imark <file.md>`, `/imark-review <file.md> [--wait] [--pane|--app]`, `/imark-notes <file.md> [--all] [--json]`. **Known CLI issue:** in an interactive `hermes --cli` session, `/imark-review` may reject the session as surface `local`. As a workaround, ask the agent to use `imark_review` on the file with `target="app"` and `wait=true`.
- **Hook**: `post_tool_call` — optionally auto-opens newly written `*plan*.md`, `*spec*.md`, or `*rfc*.md` (and `docs/plans/*.md`) files when `auto_open_plans: true`, and broadcasts file-update events for open Desktop panes.
- **Skill**: `imark-comments` — guidance for reading, addressing, and resolving inline `<!-- imark -->` notes.
- **Desktop & Dashboard surfaces**:
  - Docked Desktop reader/annotator pane (`desktop/plugin.js`), `::imark` transcript directive card, command palette entry, and statusbar indicator. At Desktop plugin load, the runtime fetches `GET /review/pending` once and then polls every 5 s while a review or delivery is outstanding (whether the pane is open or closed); separately, the pane re-checks the open document every 5 s while the pane is visible (`POLL_INTERVAL_MS = 5000`).
  - Sandboxed guest renderer (`renderer/dist/bootstrap.html` + `shell.html`) with strict CSP (`default-src 'none'`, SHA-256 script hashes) and verified part loading.
  - Host-mounted FastAPI endpoints (`dashboard/plugin_api.py`) for document read, stat, local image serving, note mutations, undo, and review decisions.

## Cross-platform limitations

- **macOS**: Tested; supports both the Hermes Desktop docked pane (`pane`) and optional native `Imark.app` launch (`app`), with `default_target: auto` selecting `pane` when Desktop is attached and `app` on CLI/TUI.
- **Linux**: `Imark.app` is macOS-only (CLI/TUI `app` targets fail cleanly when `Imark.app` is unavailable). The Desktop pane (`pane`) targets POSIX, though **Linux is untested**.
- **Windows**: **Unsupported.** `core/handshake.py` imports POSIX `fcntl` (`flock`) at module load, so the plugin cannot be imported on Windows.

## File writes, optional app launch, and composer submissions

- **Markdown writes**: `imark_resolve`, task-checkbox toggles, and Desktop note composer mutations write only to `.md` / `.markdown` files using a sibling temp file, `fsync`, and `os.replace`, preserving UTF-8 BOM, line endings, and file permissions.
- **Local image reads**: When rendering Markdown that references local images, the backend reads allowlisted image files with magic-byte validation and a 5 MiB per image, 20 MiB per document cap.
- **Pending handshake state**: `imark_review` and review decision endpoints write/consume JSON handshake files under `~/.imark/pending` (or `$IMARK_PENDING_DIR`).
- **Optional shell-free Imark launch**: When targeting `Imark.app` on macOS, the plugin invokes `/usr/bin/open -a Imark ...` via `subprocess.run(..., shell=False)` (never a shell string).
- **Composer turn submissions**: In Hermes Desktop, review decisions (**Approve** / **Send Back**) and review feedback are directed to the originating chat session's composer, not whichever chat is currently active. Delivery is refused when no session ID was recorded. If the originating composer is not visible, open that conversation and click **Retry**; the decision is retained rather than sent to a different chat.

## Permissions, security, and limitations

- **Path & safety guards**: All file reads, writes, and local image loads enforce `.md` / `.markdown` (or allowlisted image extensions with magic-byte checks, 5 MiB per image, 20 MiB per document) and Hermes's public `agent.file_safety` (`get_read_block_error`, `get_write_denied_error`). Symlinks pointing to protected paths or disallowed extensions are rejected; hardlinked files (`st_nlink != 1`) and non-regular files (FIFOs, devices) are refused.
- **Unattended execution**: `imark_review` and `auto_open_plans` fail closed on cron, messaging gateways, subagents, and unknown surfaces so unattended runs never hang waiting for GUI interaction.
- **Optimistic concurrency limits**: Document mutations use `Stamp(size, mtime_ns)` optimistic checks before write and immediately prior to `os.replace`. This is **not** a cross-process kernel lock or hardware CAS: a narrow TOCTOU window remains between the final `stat` and `os.replace`, and same-size, same-`mtime_ns` external edits are indistinguishable.
- **Async delivery caveats**:
  - A one-poll deadline window allows a rare double delivery across boundary polls.
  - Ambiguity markers for multi-window / session matching are scoped per window.
  - Dismissed review markers are persisted and are not automatically pruned.

## Isolated testing and validation

Never run tests against your live `~/.hermes` or `~/.imark` directories. See `DEVELOPMENT.md` for full setup instructions.

Run the Python release suite (creates temporary `HERMES_HOME` and `IMARK_PENDING_DIR` automatically):

```sh
export UV_PROJECT_ENVIRONMENT="$HOME/.cache/hermes-imark/test-venv"
export HERMES_AGENT_SOURCE="$HOME/.hermes/hermes-agent"
"$UV_PROJECT_ENVIRONMENT/bin/python" release_tests.py
```

Run the Node/headless Desktop & bootstrap tests:

```sh
node --test tests/test_desktop_plugin.mjs tests/test_bootstrap_client.mjs
```

Run Hermes admission checks with isolated temporary directories:

```sh
TMP_HOME=$(mktemp -d "${TMPDIR:-/tmp}/imark-gate-home.XXXXXX")
TMP_PENDING=$(mktemp -d "${TMPDIR:-/tmp}/imark-gate-pending.XXXXXX")
HERMES_HOME="$TMP_HOME" IMARK_PENDING_DIR="$TMP_PENDING" hermes plugins doctor /path/to/hermes-imark --ci
HERMES_HOME="$TMP_HOME" IMARK_PENDING_DIR="$TMP_PENDING" hermes plugins validate /path/to/hermes-imark --install-deps
```

## License

MIT — see [LICENSE](LICENSE). Bundled third-party renderer dependencies and upstream Imark notices are documented in [THIRD-PARTY.md](THIRD-PARTY.md).
