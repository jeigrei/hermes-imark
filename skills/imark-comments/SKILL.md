---
name: imark-comments
description: Use when reviewing Markdown files with Imark or addressing <!-- imark --> comments.
---

# Imark Comments & Review Workflow

Imark stores human review annotations directly inside Markdown files as HTML comments:

```markdown
<!-- imark quote="selected phrase" by="reviewer" at="2026-11-26T12:00:00Z" color="amber"
Reviewer feedback here.
-->
```

## Non-Negotiable Rules

1. **Never delete user notes.** A reviewer's `<!-- imark ... -->` block is their permanent record of what was asked. When you have addressed a note, use `imark_resolve(path, lines=[...], quotes=[...])` to stamp `resolved="YYYY-MM-DD"` onto its opening line.
2. **Ask on orphans.** If `imark_notes` reports `orphan: true` on a note, the quoted text is no longer in the document and the surrounding paragraph is not a reliable anchor. Do not guess what it referred to — ask the user.
3. **Respond before rewriting on Send Back.** When `imark_review` returns `changes_requested`:
   - Read every note and its surrounding context.
   - Reply to the reviewer quoting each note before editing the document, stating what you understood and what you intend to do.
   - Batch any clarifying questions (ambiguities, conflicts, or orphans) into that same message.
   - Push back explicitly if you believe a note is mistaken; never drop a note silently.
   - Stamp addressed notes with `imark_resolve`, then re-run `imark_review`.

## Tools

- `imark_open(path, target='auto', line=None)` — open a `.md`/`.markdown` file in the Hermes Desktop Imark pane or macOS `Imark.app`.
- `imark_review(paths=None, content=None, title=None, wait=False, target='auto', timeout_s=360)` — start a review session with **Approve** and **Send Back**. On Hermes Desktop, `wait=false` returns `awaiting_reviewer` so you can end your turn cleanly while the user reviews.
- `imark_notes(path, include_resolved=False, format='markdown')` — list active (or all) `<!-- imark -->` notes with 1-based `line` numbers, `heading`, `anchor`, and `orphan` flags.
- `imark_resolve(path, lines=None, quotes=None, date=None)` — atomically stamp `resolved="YYYY-MM-DD"` onto matching notes.

## Inline Chat Directive

In Hermes Desktop, you can place an inline Imark card on its own line in a response using the directive syntax:

```markdown
::imark{file="/abs/path/to/PLAN.md"}
```

Use `::imark{file="..."}` with an absolute or `~/` path when delivering or referencing a Markdown plan, spec, or document so the user can open it directly from the chat stream.
