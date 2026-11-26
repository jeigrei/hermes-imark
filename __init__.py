"""hermes-imark plugin registration: tools, slash commands, hooks, and bundled skill."""

from __future__ import annotations

from fnmatch import fnmatch
import json
import logging
from pathlib import Path
import shlex
from typing import Any

try:
    from . import schemas, tools
    from .core.safety import SafetyError, resolve_guarded_path
except ImportError:
    try:
        import schemas  # type: ignore[no-redef]
        import tools  # type: ignore[no-redef]
        from core.safety import SafetyError, resolve_guarded_path  # type: ignore[no-redef]
    except ImportError:
        import importlib
        import importlib.util
        import sys

        _pkg_name = "_hermes_imark_plugin"
        _root = Path(__file__).resolve().parent
        if _pkg_name not in sys.modules:
            _spec = importlib.util.spec_from_file_location(
                _pkg_name,
                _root / "__init__.py",
                submodule_search_locations=[str(_root)],
            )
            assert _spec is not None and _spec.loader is not None
            _pkg = importlib.util.module_from_spec(_spec)
            _pkg.__path__ = [str(_root)]  # type: ignore[attr-defined]
            sys.modules[_pkg_name] = _pkg
        schemas = importlib.import_module(f"{_pkg_name}.schemas")  # type: ignore[no-redef]
        tools = importlib.import_module(f"{_pkg_name}.tools")  # type: ignore[no-redef]
        _safety_mod = importlib.import_module(f"{_pkg_name}.core.safety")
        SafetyError = _safety_mod.SafetyError  # type: ignore[misc,no-redef]
        resolve_guarded_path = _safety_mod.resolve_guarded_path  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

_PLAN_PATTERNS = ("*plan*.md", "*spec*.md", "*rfc*.md", "*plan*.markdown", "*spec*.markdown", "*rfc*.markdown")
_V4A_PATH_PREFIXES = (
    "*** Update File:",
    "*** Add File:",
    "*** Move to:",
)


def _parse_tool_result(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        text = result.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            return None
    return None


def _is_successful_write(result: Any) -> bool:
    if result is None:
        return False
    parsed = _parse_tool_result(result)
    if parsed is not None:
        if parsed.get("error"):
            return False
        if parsed.get("ok") is False or parsed.get("success") is False:
            return False
        return True
    if isinstance(result, str):
        lowered = result.strip().lower()
        if lowered.startswith(("error:", "failed:", "denied:")):
            return False
        return bool(lowered)
    return False


def _matches_plan_path(canonical: Path) -> bool:
    name = canonical.name.lower()
    if any(fnmatch(name, pat) for pat in _PLAN_PATTERNS):
        return True
    parts = [p.lower() for p in canonical.parts]
    for i in range(len(parts) - 1):
        if parts[i] == "docs" and parts[i + 1] == "plans":
            return True
    return False


def _extract_v4a_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    last_was_update = False
    for raw_line in patch_text.splitlines():
        line = raw_line.strip()
        if line.startswith("*** Update File:"):
            candidate = line[len("*** Update File:"):].strip()
            if candidate:
                paths.append(candidate)
                last_was_update = True
            else:
                last_was_update = False
        elif line.startswith("*** Add File:"):
            candidate = line[len("*** Add File:"):].strip()
            if candidate:
                paths.append(candidate)
            last_was_update = False
        elif line.startswith("*** Move to:"):
            candidate = line[len("*** Move to:"):].strip()
            if last_was_update and paths:
                paths.pop()
            if candidate:
                paths.append(candidate)
            last_was_update = False
        elif line.startswith("*** "):
            last_was_update = False
    deduped: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped


def _make_post_tool_call_hook(ctx: Any):
    def _on_post_tool_call(
        tool_name: str | None = None,
        args: dict[str, Any] | None = None,
        result: Any = None,
        **kwargs: Any,
    ) -> None:
        if tool_name not in ("write_file", "patch"):
            return
        if not isinstance(args, dict):
            return

        status = kwargs.get("status")
        if status is not None:
            if str(status).strip().lower() != "ok":
                return
            if result is not None and not _is_successful_write(result):
                return
        elif not _is_successful_write(result):
            return

        candidate_paths: list[str] = []
        if tool_name == "patch" and args.get("mode") == "patch":
            patch_text = args.get("patch")
            if isinstance(patch_text, str) and patch_text.strip():
                candidate_paths = _extract_v4a_paths(patch_text)
        else:
            raw_path = args.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                candidate_paths = [raw_path]

        if not candidate_paths:
            return

        validated: list[Path] = []
        seen_canonical: set[Path] = set()
        for raw_path in candidate_paths:
            try:
                resolved_input = tools.resolve_input_path(raw_path, ctx)
                canonical = resolve_guarded_path(resolved_input, write=True)
            except (SafetyError, ValueError, OSError):
                continue
            if canonical not in seen_canonical:
                seen_canonical.add(canonical)
                validated.append(canonical)

        if not validated:
            return

        try:
            from hermes_cli.plugin_events import broadcast_plugin_event

            auto_open = False
            if callable(getattr(ctx, "get_config", None)):
                auto_open = bool(ctx.get_config("auto_open_plans", default=False))

            desktop_interactive = False
            if auto_open and tool_name == "write_file":
                block_msg, surface = tools._check_interactive_surface(ctx, kwargs)
                desktop_interactive = block_msg is None and surface == "desktop"

            for canonical in validated:
                broadcast_plugin_event(
                    "imark",
                    "file.changed",
                    {"path": str(canonical), "tool": tool_name},
                )
                if desktop_interactive and _matches_plan_path(canonical):
                    broadcast_plugin_event(
                        "imark",
                        "file.opened",
                        {"path": str(canonical), "auto_opened": True},
                    )
        except Exception:
            logger.debug("imark post_tool_call broadcast skipped", exc_info=True)

    return _on_post_tool_call


def _cmd_imark(ctx: Any, raw_args: str, **kwargs: Any) -> str:
    try:
        tokens = shlex.split(raw_args or "")
    except ValueError as exc:
        return f"Invalid arguments: {exc}"
    if not tokens:
        return "Usage: /imark <file.md> [--pane|--app] [--line N]"

    path: str | None = None
    target = "auto"
    line: int | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--pane":
            target = "pane"
        elif tok == "--app":
            target = "app"
        elif tok == "--line" and i + 1 < len(tokens):
            i += 1
            try:
                line = int(tokens[i])
            except ValueError:
                return f"Invalid --line value: {tokens[i]!r}"
        elif path is None:
            path = tok
        i += 1

    if not path:
        return "Usage: /imark <file.md> [--pane|--app] [--line N]"

    res = json.loads(tools.imark_open({"path": path, "target": target, "line": line}, ctx=ctx, **kwargs))
    if not res.get("ok"):
        return f"Error ({res.get('error', 'failed')}): {res.get('message', '')}"
    return f"Opened {res['path']} in Imark ({res['target']})."


def _cmd_imark_review(ctx: Any, raw_args: str, **kwargs: Any) -> str:
    try:
        tokens = shlex.split(raw_args or "")
    except ValueError as exc:
        return f"Invalid arguments: {exc}"
    if not tokens:
        return "Usage: /imark-review <file.md> [more.md ...] [--wait] [--pane|--app]"

    paths: list[str] = []
    wait = False
    target = "auto"
    for tok in tokens:
        if tok == "--wait":
            wait = True
        elif tok == "--pane":
            target = "pane"
        elif tok == "--app":
            target = "app"
        else:
            paths.append(tok)

    if not paths:
        return "Usage: /imark-review <file.md> [more.md ...] [--wait] [--pane|--app]"

    res = json.loads(
        tools.imark_review(
            {"paths": paths, "wait": wait, "target": target},
            ctx=ctx,
            **kwargs,
        )
    )
    if not res.get("ok"):
        return f"Error ({res.get('error', 'failed')}): {res.get('message', '')}"
    status = res.get("status")
    if status == "awaiting_reviewer":
        return f"Opened {res['file']} for Imark review ({res['target']})."
    if status == "pending":
        return res.get("message", "Review is still pending.")
    if status == "approved":
        return f"Approved: {res['file']}."
    if status == "changes_requested":
        return res.get("feedback", f"Changes requested on {res['file']}.")
    return json.dumps(res)


def _cmd_imark_notes(ctx: Any, raw_args: str, **kwargs: Any) -> str:
    try:
        tokens = shlex.split(raw_args or "")
    except ValueError as exc:
        return f"Invalid arguments: {exc}"
    if not tokens:
        return "Usage: /imark-notes <file.md> [--all] [--json]"

    path: str | None = None
    include_resolved = False
    fmt = "markdown"
    for tok in tokens:
        if tok == "--all":
            include_resolved = True
        elif tok == "--json":
            fmt = "json"
        elif path is None:
            path = tok

    if not path:
        return "Usage: /imark-notes <file.md> [--all] [--json]"

    raw = tools.imark_notes(
        {"path": path, "include_resolved": include_resolved, "format": fmt},
        ctx=ctx,
        **kwargs,
    )
    res = json.loads(raw)
    if not res.get("ok"):
        return f"Error ({res.get('error', 'failed')}): {res.get('message', '')}"
    if fmt == "json":
        return raw
    header = f"# Notes in {res['path']} ({res['count']} shown"
    if res.get("resolved_hidden"):
        header += f", {res['resolved_hidden']} resolved hidden"
    header += ")\n\n"
    return header + res.get("markdown", "")


def register(ctx: Any) -> None:
    """Register Imark tools, slash commands, post_tool_call hook, and skill."""
    tools.bind_context(ctx)

    ctx.register_tool(
        name="imark_open",
        toolset="imark",
        schema=schemas.IMARK_OPEN,
        handler=tools.imark_open,
    )
    ctx.register_tool(
        name="imark_review",
        toolset="imark",
        schema=schemas.IMARK_REVIEW,
        handler=tools.imark_review,
    )
    ctx.register_tool(
        name="imark_notes",
        toolset="imark",
        schema=schemas.IMARK_NOTES,
        handler=tools.imark_notes,
    )
    ctx.register_tool(
        name="imark_resolve",
        toolset="imark",
        schema=schemas.IMARK_RESOLVE,
        handler=tools.imark_resolve,
    )

    ctx.register_command(
        "imark",
        handler=lambda raw, **kw: _cmd_imark(ctx, raw, **kw),
        description="Open a Markdown file in Imark",
        args_hint="<file.md>",
    )
    ctx.register_command(
        "imark-review",
        handler=lambda raw, **kw: _cmd_imark_review(ctx, raw, **kw),
        description="Start an Imark review on one or more Markdown files",
        args_hint="<file.md> [--wait] [--pane|--app]",
    )
    ctx.register_command(
        "imark-notes",
        handler=lambda raw, **kw: _cmd_imark_notes(ctx, raw, **kw),
        description="List <!-- imark --> notes in a Markdown file",
        args_hint="<file.md> [--all] [--json]",
    )

    ctx.register_hook("post_tool_call", _make_post_tool_call_hook(ctx))

    skill_md = Path(__file__).parent / "skills" / "imark-comments" / "SKILL.md"
    if skill_md.exists():
        ctx.register_skill("imark-comments", skill_md)
