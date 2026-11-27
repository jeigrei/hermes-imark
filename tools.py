"""Tool handlers and surface/launch helpers for hermes-imark."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

try:
    from .core.comments import format_notes, parse_notes, resolve_notes
    from .core.handshake import (
        MAX_WAIT_SECONDS,
        HandshakeError,
        ReviewDecision,
        ReviewRequest,
        acknowledge_decision,
        consume_decision,
        current_profile_name,
        effective_delivery_mode,
        format_review_prompt,
        recover_reviews,
        request_review,
        send_back_feedback,
        set_delivery_mode,
        wait_for_decision,
        withdraw,
    )
    from .core.safety import (
        FileChangedError,
        ImarkError,
        SafetyError,
        UnreadableError,
        read_guarded_text,
        resolve_guarded_path,
    )
except ImportError:
    from core.comments import format_notes, parse_notes, resolve_notes
    from core.handshake import (
        MAX_WAIT_SECONDS,
        HandshakeError,
        ReviewDecision,
        ReviewRequest,
        acknowledge_decision,
        consume_decision,
        current_profile_name,
        effective_delivery_mode,
        format_review_prompt,
        recover_reviews,
        request_review,
        send_back_feedback,
        set_delivery_mode,
        wait_for_decision,
        withdraw,
    )
    from core.safety import (
        FileChangedError,
        ImarkError,
        SafetyError,
        UnreadableError,
        read_guarded_text,
        resolve_guarded_path,
    )

logger = logging.getLogger(__name__)

INTERACTIVE_SURFACES = frozenset({"cli", "tui", "desktop"})
VALID_TARGETS = frozenset({"auto", "pane", "app"})
IMARK_APP_PATHS = (
    Path("/Applications/Imark.app"),
    Path.home() / "Applications" / "Imark.app",
)

_BOUND_CTX: Any = None


def bind_context(ctx: Any) -> None:
    """Bind the active PluginContext for tool and command invocations."""
    global _BOUND_CTX
    _BOUND_CTX = ctx


def get_bound_context() -> Any:
    """Return the bound PluginContext, if any."""
    return _BOUND_CTX


def _json_error(error: str, message: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "error": error, "message": message}
    payload.update(extra)
    return json.dumps(payload)


def _json_ok(payload: dict[str, Any]) -> str:
    out = {"ok": True}
    out.update(payload)
    return json.dumps(out)


def _is_subagent(kwargs: dict[str, Any]) -> bool:
    turn_origin = kwargs.get("turn_origin")
    if isinstance(turn_origin, str) and turn_origin.startswith("plugin_fork:"):
        return True
    try:
        from agent.subagent_lifecycle import get_active_subagent_parent

        agent = get_active_subagent_parent()
        if agent is not None:
            if getattr(agent, "platform", None) == "subagent":
                return True
            depth = getattr(agent, "_delegate_depth", 0)
            if isinstance(depth, (int, float)) and depth > 0:
                return True
    except Exception:
        pass
    try:
        from gateway.session_context import get_session_env

        if get_session_env("HERMES_SINGLE_QUERY_SESSION", "").strip() == "1":
            return True
        if get_session_env("HERMES_KANBAN_TASK", "").strip():
            return True
    except Exception:
        if os.environ.get("HERMES_SINGLE_QUERY_SESSION", "").strip() == "1":
            return True
        if os.environ.get("HERMES_KANBAN_TASK", "").strip():
            return True
    return False


def _check_interactive_surface(ctx: Any, kwargs: dict[str, Any]) -> tuple[str | None, str]:
    """Verify the current execution is on an interactive local surface; fail closed."""
    if ctx is None:
        return (
            "No plugin context available to verify an interactive surface.",
            "",
        )

    try:
        cron_exec = ctx.current_cron_execution()
    except Exception:
        return (
            "Unable to verify cron execution state; refusing interactive UI launch.",
            "",
        )
    if cron_exec:
        return (
            "Imark UI launch and review wait are disabled during cron execution.",
            "",
        )

    if _is_subagent(kwargs):
        return (
            "Imark UI launch and review wait are disabled inside subagent or unattended runs.",
            "",
        )

    try:
        raw_surface = ctx.session_surface()
    except Exception:
        return (
            "Unable to determine session surface; refusing interactive UI launch.",
            "",
        )

    surface = raw_surface.strip().lower() if isinstance(raw_surface, str) else ""
    if surface not in INTERACTIVE_SURFACES:
        return (
            f"Imark UI launch and review wait require an interactive local surface "
            f"(cli, tui, desktop); current surface is {surface or 'unknown'!r}.",
            surface,
        )
    return None, surface


def _resolve_cwd(ctx: Any) -> str:
    if ctx is not None and callable(getattr(ctx, "session_cwd", None)):
        try:
            cwd = ctx.session_cwd()
            if isinstance(cwd, str) and cwd.strip():
                return cwd.strip()
        except Exception:
            pass
    try:
        from agent.runtime_cwd import resolve_agent_cwd

        cwd_path = resolve_agent_cwd()
        if cwd_path:
            return os.fspath(cwd_path)
    except Exception:
        pass
    return os.getcwd()


def resolve_input_path(raw_path: str, ctx: Any = None) -> str:
    """Resolve relative paths against the session cwd while preserving special prefixes."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Path must be a non-empty string.")
    stripped = raw_path.strip()
    if stripped.startswith(("\\\\", "//")):
        return stripped
    expanded = os.path.expanduser(stripped)
    if os.path.isabs(expanded):
        return stripped
    base = _resolve_cwd(ctx)
    return os.path.join(base, expanded)


def _get_config_value(ctx: Any, key: str, default: Any) -> Any:
    if ctx is not None and callable(getattr(ctx, "get_config", None)):
        try:
            return ctx.get_config(key, default=default)
        except Exception:
            return default
    return default


def _resolve_target(requested: str | None, surface: str, ctx: Any) -> tuple[str | None, str | None]:
    target = (requested or "auto").strip().lower() if isinstance(requested, str) else "auto"
    if target not in VALID_TARGETS:
        return None, f"Invalid target {requested!r}; expected one of 'auto', 'pane', 'app'."
    if target == "auto":
        cfg_target = _get_config_value(ctx, "default_target", "auto")
        if isinstance(cfg_target, str) and cfg_target.strip().lower() in ("pane", "app"):
            target = cfg_target.strip().lower()
        else:
            target = "pane" if surface == "desktop" else "app"
    return target, None


def _is_imark_app_installed() -> bool:
    return any(p.exists() for p in IMARK_APP_PATHS)


def _launch_imark_app(path: Path) -> tuple[str | None, str | None]:
    """Launch macOS Imark.app with fixed shell-free argv."""
    if sys.platform != "darwin":
        return (
            "platform_unsupported",
            f"Native Imark.app is only supported on macOS (current platform: {sys.platform}).",
        )
    if not _is_imark_app_installed():
        return (
            "app_not_found",
            "Imark.app was not found in /Applications/Imark.app or ~/Applications/Imark.app.",
        )
    argv = ["/usr/bin/open", "-a", "Imark", str(path)]
    try:
        proc = subprocess.run(argv, check=False, capture_output=True, text=True)
    except OSError as exc:
        return ("app_launch_failed", f"Failed to invoke /usr/bin/open: {exc}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return (
            "app_launch_failed",
            detail or f"/usr/bin/open exited with status {proc.returncode}.",
        )
    return None, None


def _broadcast_event(event: str, payload: dict[str, Any]) -> None:
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event("imark", event, payload)
    except Exception:
        logger.debug("Unable to broadcast imark event %s", event, exc_info=True)


def imark_open(args: dict[str, Any], *, ctx: Any = None, **kwargs: Any) -> str:
    """Open a guarded .md/.markdown file in the Desktop Imark pane or macOS Imark.app."""
    active_ctx = ctx if ctx is not None else _BOUND_CTX
    block_msg, surface = _check_interactive_surface(active_ctx, kwargs)
    if block_msg is not None:
        return _json_error("interactive_surface_required", block_msg, surface=surface or None)

    raw_path = args.get("path")
    target_arg = args.get("target", "auto")
    line = args.get("line")

    if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
        return _json_error("invalid_arguments", "'line' must be a positive integer when provided.")

    target, target_err = _resolve_target(target_arg, surface, active_ctx)
    if target_err is not None or target is None:
        return _json_error("invalid_target", target_err or "Invalid target.")

    try:
        resolved_input = resolve_input_path(raw_path, active_ctx)  # type: ignore[arg-type]
        canonical, _, _, _ = read_guarded_text(resolved_input)
    except ValueError as exc:
        return _json_error("invalid_path", str(exc))
    except SafetyError as exc:
        return _json_error("safety_denied", str(exc))
    except (UnreadableError, ImarkError, OSError) as exc:
        return _json_error("unreadable_file", str(exc))

    if target == "pane":
        if surface != "desktop":
            return _json_error(
                "pane_unavailable",
                f"Hermes Desktop Imark pane is unavailable on surface {surface!r}; use target='app' on macOS.",
            )
        payload: dict[str, Any] = {"path": str(canonical)}
        if line is not None:
            payload["line"] = line
        session_id = kwargs.get("conversation_id") or kwargs.get("session_id")
        if session_id:
            payload["session_id"] = str(session_id)
        _broadcast_event("file.opened", payload)
        return _json_ok({"target": "pane", "path": str(canonical), "line": line})

    err_code, err_msg = _launch_imark_app(canonical)
    if err_code is not None:
        return _json_error(err_code, err_msg or "Failed to launch Imark.app.")
    return _json_ok({"target": "app", "path": str(canonical), "line": line})


def _awaiting_reviewer_result(target: str, req: ReviewRequest) -> str:
    return _json_ok(
        {
            "status": "awaiting_reviewer",
            "target": target,
            "nonce": req.nonce,
            "file": str(req.target),
            "ephemeral": req.ephemeral,
            "instruction": (
                "The document is open in Imark with Approve and Send Back actions. "
                "Briefly tell the user what to review and END YOUR TURN now; their decision "
                "and inline notes will arrive when they approve or send back."
            ),
        }
    )


def _pending_result(
    target: str,
    req: ReviewRequest,
    bounded_timeout: float,
    *,
    surface: str = "",
) -> str:
    file_str = str(req.target)
    if surface == "desktop":
        message = (
            "Review is still pending after timeout. The request remains active in async "
            "Desktop mode; end your turn and the verdict will arrive in chat when the "
            "reviewer decides."
        )
    else:
        message = (
            "Review is still pending after timeout. The request remains active; "
            "ask the user to finish reviewing and call imark_review again with "
            f"paths=[{json.dumps(file_str)}] to resume."
        )
    return _json_ok(
        {
            "status": "pending",
            "target": target,
            "nonce": req.nonce,
            "file": file_str,
            "ephemeral": req.ephemeral,
            "timeout_s": bounded_timeout,
            "message": message,
        }
    )


def _decision_result(decision: ReviewDecision, target: str, req: ReviewRequest) -> str:
    if decision.approved:
        return _json_ok(
            {
                "status": "approved",
                "approved": True,
                "verdict": decision.verdict,
                "target": target,
                "nonce": req.nonce,
                "file": str(req.target),
                "ephemeral": req.ephemeral,
                "notes": decision.notes,
                "prompt": format_review_prompt(decision, req.target, tool_name="imark_review"),
                "decided_at": decision.decided_at,
                "source": decision.source,
            }
        )

    return _json_ok(
        {
            "status": "changes_requested",
            "approved": False,
            "verdict": decision.verdict,
            "target": target,
            "nonce": req.nonce,
            "file": str(req.target),
            "ephemeral": req.ephemeral,
            "notes": decision.notes,
            "feedback": send_back_feedback(decision, req.target, tool_name="imark_review"),
            "decided_at": decision.decided_at,
            "source": decision.source,
        }
    )


def _find_matching_outstanding_review(
    resolved_paths: list[str],
    *,
    session_id: str | None,
    profile: str,
) -> ReviewRequest | None:
    if len(resolved_paths) == 1:
        canonical_target = str(resolve_guarded_path(resolved_paths[0], write=False))
        source_canonicals: tuple[str, ...] | None = None
    else:
        canonical_target = ""
        source_canonicals = tuple(
            str(resolve_guarded_path(p, write=False)) for p in resolved_paths
        )

    for existing_req, _ in reversed(recover_reviews(include_decided=True)):
        existing_profile = existing_req.profile or current_profile_name()
        if existing_profile != profile:
            continue
        if existing_req.session_id != session_id:
            continue
        if len(resolved_paths) == 1:
            if str(existing_req.canonical_path) == canonical_target:
                return existing_req
        elif (
            existing_req.ephemeral
            and source_canonicals is not None
            and tuple(existing_req.source_files) == source_canonicals
        ):
            return existing_req
    return None


def _show_review_on_target(target: str, req: ReviewRequest) -> tuple[str | None, str | None]:
    if target == "pane":
        _broadcast_event(
            "review.opened",
            {
                "nonce": req.nonce,
                "file": str(req.target),
                "canonical_path": str(req.canonical_path),
                "ephemeral": req.ephemeral,
                "session_id": req.session_id,
                "profile": req.profile,
                "deliveryMode": effective_delivery_mode(req),
            },
        )
        return None, None
    return _launch_imark_app(req.target)


def imark_review(args: dict[str, Any], *, ctx: Any = None, **kwargs: Any) -> str:
    """Register and open a guarded Markdown review (in-place or ephemeral)."""
    active_ctx = ctx if ctx is not None else _BOUND_CTX
    block_msg, surface = _check_interactive_surface(active_ctx, kwargs)
    if block_msg is not None:
        return _json_error("interactive_surface_required", block_msg, surface=surface or None)

    paths = args.get("paths")
    content = args.get("content")
    title = args.get("title")
    raw_wait = args.get("wait", False)
    target_arg = args.get("target", "auto")
    raw_timeout = args.get("timeout_s", 360)

    if "wait" in args and raw_wait is not None and not isinstance(raw_wait, bool):
        return _json_error("invalid_arguments", "'wait' must be a boolean.")
    wait = bool(raw_wait) if raw_wait is not None else False
    should_wait = wait or (surface != "desktop")

    if paths is not None and content is not None:
        return _json_error("invalid_arguments", "Pass either 'paths' or 'content', not both.")
    if paths is None and content is None:
        return _json_error("invalid_arguments", "Either 'paths' or 'content' is required.")

    if isinstance(paths, str):
        paths_list: list[str] | None = [paths]
    elif isinstance(paths, Sequence):
        paths_list = list(paths)
    elif paths is None:
        paths_list = None
    else:
        return _json_error("invalid_arguments", "'paths' must be a list of file paths.")

    if paths_list is not None and not paths_list:
        return _json_error("invalid_arguments", "'paths' must not be empty.")

    try:
        timeout_val = float(raw_timeout)
    except (TypeError, ValueError):
        return _json_error("invalid_arguments", "'timeout_s' must be a number.")
    bounded_timeout = min(max(1.0, timeout_val), MAX_WAIT_SECONDS)

    target, target_err = _resolve_target(target_arg, surface, active_ctx)
    if target_err is not None or target is None:
        return _json_error("invalid_target", target_err or "Invalid target.")

    if target == "pane" and surface != "desktop":
        return _json_error(
            "pane_unavailable",
            f"Hermes Desktop Imark pane is unavailable on surface {surface!r}; use target='app' on macOS.",
        )

    resolved_paths: list[str] | None = None
    if paths_list is not None:
        resolved_paths = []
        try:
            for p in paths_list:
                resolved_paths.append(resolve_input_path(p, active_ctx))
        except ValueError as exc:
            return _json_error("invalid_path", str(exc))

    clock_fn: Callable[[], float] | None = kwargs.get("_clock")
    sleep_fn: Callable[[float], None] | None = kwargs.get("_sleep_fn")
    poll_s = float(kwargs.get("_poll_s", 0.5))

    session_id = kwargs.get("conversation_id") or kwargs.get("session_id")
    session_id_str = str(session_id) if session_id else None
    active_profile = current_profile_name()
    initial_delivery_mode = "async" if (surface == "desktop" and not should_wait) else "tool"
    wait_deadline = (time.time() + bounded_timeout) if should_wait else None

    if resolved_paths is not None:
        try:
            existing_req = _find_matching_outstanding_review(
                resolved_paths,
                session_id=session_id_str,
                profile=active_profile,
            )
        except SafetyError as exc:
            return _json_error("safety_denied", str(exc))
        except (HandshakeError, UnreadableError, ImarkError, OSError, ValueError) as exc:
            return _json_error("review_error", str(exc))

        if existing_req is not None:
            decision = consume_decision(existing_req)
            if decision is not None:
                acknowledge_decision(existing_req)
                return _decision_result(decision, target, existing_req)
            if (
                existing_req.delivery_mode != initial_delivery_mode
                or existing_req.surface != surface
                or (should_wait and existing_req.wait_deadline != wait_deadline)
            ):
                existing_req = set_delivery_mode(
                    existing_req,
                    initial_delivery_mode,
                    wait_deadline=wait_deadline,
                    surface=surface,
                )
            err_code, err_msg = _show_review_on_target(target, existing_req)
            if err_code is not None:
                return _json_error(err_code, err_msg or "Failed to launch Imark.app.")
            if not should_wait:
                return _awaiting_reviewer_result(target, existing_req)
            decision = wait_for_decision(
                existing_req,
                timeout_s=bounded_timeout,
                poll_s=poll_s,
                clock=clock_fn,
                sleep_fn=sleep_fn,
            )
            if decision is None:
                if surface == "desktop":
                    existing_req = set_delivery_mode(existing_req, "async", wait_deadline=None)
                return _pending_result(target, existing_req, bounded_timeout, surface=surface)
            acknowledge_decision(existing_req)
            return _decision_result(decision, target, existing_req)

    author_cfg = _get_config_value(active_ctx, "author_name", "")
    author = (
        author_cfg.strip()
        if isinstance(author_cfg, str) and author_cfg.strip()
        else (os.environ.get("USER") or "hermes")
    )

    try:
        req = request_review(
            path=resolved_paths,
            content=content,
            title=title,
            by=author,
            session_id=session_id_str,
            profile=active_profile,
            delivery_mode=initial_delivery_mode,
            surface=surface,
            wait_deadline=wait_deadline,
        )
    except SafetyError as exc:
        return _json_error("safety_denied", str(exc))
    except (HandshakeError, UnreadableError, ImarkError, OSError, ValueError) as exc:
        return _json_error("review_error", str(exc))

    err_code, err_msg = _show_review_on_target(target, req)
    if err_code is not None:
        withdraw(req)
        return _json_error(err_code, err_msg or "Failed to launch Imark.app.")

    if not should_wait:
        return _awaiting_reviewer_result(target, req)

    decision = wait_for_decision(
        req,
        timeout_s=bounded_timeout,
        poll_s=poll_s,
        clock=clock_fn,
        sleep_fn=sleep_fn,
    )
    if decision is None:
        if surface == "desktop":
            req = set_delivery_mode(req, "async", wait_deadline=None)
        return _pending_result(target, req, bounded_timeout, surface=surface)

    acknowledge_decision(req)
    return _decision_result(decision, target, req)


def imark_notes(args: dict[str, Any], *, ctx: Any = None, **kwargs: Any) -> str:
    """Read and parse <!-- imark ... --> annotations from a guarded Markdown file."""
    active_ctx = ctx if ctx is not None else _BOUND_CTX
    raw_path = args.get("path")
    raw_include_resolved = args.get("include_resolved", False)
    if (
        "include_resolved" in args
        and raw_include_resolved is not None
        and not isinstance(raw_include_resolved, bool)
    ):
        return _json_error("invalid_arguments", "'include_resolved' must be a boolean.")
    include_resolved = bool(raw_include_resolved) if raw_include_resolved is not None else False
    fmt = args.get("format", "markdown")

    if not isinstance(fmt, str) or fmt not in ("markdown", "json"):
        return _json_error("invalid_format", "format must be 'markdown' or 'json'.")

    try:
        resolved_input = resolve_input_path(raw_path, active_ctx)  # type: ignore[arg-type]
        canonical, text, _, _ = read_guarded_text(resolved_input)
    except ValueError as exc:
        return _json_error("invalid_path", str(exc))
    except SafetyError as exc:
        return _json_error("safety_denied", str(exc))
    except (UnreadableError, ImarkError, OSError) as exc:
        return _json_error("unreadable_file", str(exc))

    all_notes = parse_notes(text)
    resolved_count = sum(1 for n in all_notes if n.get("resolved"))
    notes = all_notes if include_resolved else [n for n in all_notes if not n.get("resolved")]
    resolved_hidden = 0 if include_resolved else resolved_count

    if fmt == "json":
        return _json_ok(
            {
                "path": str(canonical),
                "count": len(notes),
                "resolved_hidden": resolved_hidden,
                "notes": notes,
            }
        )

    return _json_ok(
        {
            "path": str(canonical),
            "count": len(notes),
            "resolved_hidden": resolved_hidden,
            "markdown": format_notes(notes),
        }
    )


def imark_resolve(args: dict[str, Any], *, ctx: Any = None, **kwargs: Any) -> str:
    """Atomically stamp resolved='YYYY-MM-DD' onto matching <!-- imark --> notes."""
    active_ctx = ctx if ctx is not None else _BOUND_CTX
    raw_path = args.get("path")
    lines = args.get("lines")
    quotes = args.get("quotes")
    date = args.get("date")

    zero_based_lines: list[int] | None = None
    if lines is not None:
        if not isinstance(lines, list):
            return _json_error("invalid_arguments", "'lines' must be a list of 1-based integers.")
        zero_based_lines = []
        for item in lines:
            if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                return _json_error("invalid_arguments", "Each entry in 'lines' must be a 1-based integer >= 1.")
            zero_based_lines.append(item - 1)

    quote_list: list[str] | None = None
    if quotes is not None:
        if not isinstance(quotes, list) or not all(isinstance(q, str) for q in quotes):
            return _json_error("invalid_arguments", "'quotes' must be a list of strings.")
        quote_list = quotes

    if not zero_based_lines and not quote_list:
        return _json_error("invalid_arguments", "Provide at least one of 'lines' or 'quotes'.")

    if date is not None and not isinstance(date, str):
        return _json_error("invalid_arguments", "'date' must be a string in YYYY-MM-DD format.")

    try:
        resolved_input = resolve_input_path(raw_path, active_ctx)  # type: ignore[arg-type]
        res = resolve_notes(
            resolved_input,
            lines=zero_based_lines,
            quotes=quote_list,
            date=date,
        )
        canonical = resolve_guarded_path(resolved_input, write=False)
    except ValueError as exc:
        return _json_error("invalid_path", str(exc))
    except SafetyError as exc:
        return _json_error("safety_denied", str(exc))
    except FileChangedError as exc:
        return _json_error("file_changed", str(exc))
    except (UnreadableError, ImarkError, OSError) as exc:
        return _json_error("resolve_failed", str(exc))

    return _json_ok(
        {
            "path": str(canonical),
            "resolved_count": res["resolved_count"],
            "resolved_lines": [idx + 1 for idx in res["resolved_lines"]],
            "stamp": res["stamp"].to_dict(),
        }
    )
