"""LLM-facing JSON schemas for hermes-imark agent tools."""

from __future__ import annotations

IMARK_OPEN = {
    "name": "imark_open",
    "description": (
        "Open a Markdown (.md or .markdown) file in the Hermes Desktop Imark pane "
        "or macOS Imark.app for reading and inline annotation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the .md or .markdown file to open.",
            },
            "target": {
                "type": "string",
                "enum": ["auto", "pane", "app"],
                "default": "auto",
                "description": (
                    "Viewer target: 'auto' (Desktop pane on Desktop, Imark.app on macOS CLI/TUI), "
                    "'pane' (Hermes Desktop Imark pane), or 'app' (macOS Imark.app)."
                ),
            },
            "line": {
                "type": "integer",
                "minimum": 1,
                "description": "Optional 1-based line number to scroll to.",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}

IMARK_REVIEW = {
    "name": "imark_review",
    "description": (
        "Request a human Markdown review with Approve and Send Back actions. "
        "Pass either 'paths' (a single .md/.markdown file reviewed in place, or multiple files "
        "combined into an ephemeral review document) or raw Markdown 'content'. "
        "On Hermes Desktop, defaults to non-blocking async handoff (wait=false)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "description": (
                    "One or more .md/.markdown file paths to review. A single file is reviewed "
                    "in place; multiple files create an ephemeral review document."
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "Raw Markdown content to review as an ephemeral document "
                    "(mutually exclusive with paths)."
                ),
            },
            "title": {
                "type": "string",
                "description": "Optional title for ephemeral multi-file or content reviews.",
            },
            "wait": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Wait synchronously for Approve / Send Back (bounded to 390s max). "
                    "Defaults to false for non-blocking Desktop turn handoff; on CLI/TUI "
                    "imark_review always performs a bounded wait."
                ),
            },
            "target": {
                "type": "string",
                "enum": ["auto", "pane", "app"],
                "default": "auto",
                "description": (
                    "Viewer target: 'auto' (Desktop pane on Desktop, Imark.app on macOS CLI/TUI), "
                    "'pane' (Hermes Desktop Imark pane), or 'app' (macOS Imark.app)."
                ),
            },
            "timeout_s": {
                "type": "integer",
                "minimum": 1,
                "maximum": 390,
                "default": 360,
                "description": "Maximum seconds to wait when wait=true (capped at 390).",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
}

IMARK_NOTES = {
    "name": "imark_notes",
    "description": (
        "Read and parse inline <!-- imark ... --> annotations from a .md or .markdown file, "
        "including quote, author, line number, section heading, and orphan status."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the .md or .markdown file to inspect.",
            },
            "include_resolved": {
                "type": "boolean",
                "default": False,
                "description": "Whether to include notes that already have a resolved=\"...\" attribute.",
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "json"],
                "default": "markdown",
                "description": "Output format: 'markdown' (human/agent readable) or 'json' (structured list).",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}

IMARK_RESOLVE = {
    "name": "imark_resolve",
    "description": (
        "Atomically stamp resolved=\"YYYY-MM-DD\" onto matching <!-- imark ... --> opening lines "
        "in a .md or .markdown file. Never delete user notes; mark them resolved after addressing them."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the .md or .markdown file.",
            },
            "lines": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "description": "1-based line numbers of <!-- imark opening lines (as returned by imark_notes).",
            },
            "quotes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Exact quote=\"...\" attribute values of notes to mark resolved.",
            },
            "date": {
                "type": "string",
                "description": "Optional YYYY-MM-DD resolution date (defaults to today UTC).",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}
