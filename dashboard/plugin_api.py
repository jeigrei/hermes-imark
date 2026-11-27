"""FastAPI dashboard adapter for hermes-imark, mounted at /api/plugins/imark/."""

from __future__ import annotations

import base64
import errno
import hashlib
import importlib
import importlib.util
import os
from pathlib import Path
import re
import stat
import sys
import threading
from typing import Any, Callable, Coroutine, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _load_plugin_modules() -> tuple[Any, Any, Any, Any]:
    """Import sibling plugin modules via package-relative imports without polluting sys.modules."""
    try:
        from .. import tools as tools_mod
        from ..core import comments as comments_mod
        from ..core import handshake as handshake_mod
        from ..core import safety as safety_mod

        return tools_mod, comments_mod, handshake_mod, safety_mod
    except ImportError:
        pass

    init_path = _PLUGIN_ROOT / "__init__.py"
    pkg_name: str | None = None
    for mod_name, mod in list(sys.modules.items()):
        if not (
            mod_name.startswith("hermes_plugins.")
            or mod_name.startswith("_hermes_imark_plugin")
        ):
            continue
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        try:
            if Path(mod_file).resolve() == init_path:
                pkg_name = mod_name
                break
        except OSError:
            continue

    if pkg_name is None:
        digest = hashlib.sha256(str(_PLUGIN_ROOT).encode("utf-8")).hexdigest()[:12]
        pkg_name = f"_hermes_imark_plugin_{digest}"
        if pkg_name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                pkg_name,
                init_path,
                submodule_search_locations=[str(_PLUGIN_ROOT)],
            )
            if spec is None or spec.loader is None:
                raise ImportError(f"Unable to load hermes-imark package from {_PLUGIN_ROOT}")
            pkg = importlib.util.module_from_spec(spec)
            pkg.__path__ = [str(_PLUGIN_ROOT)]  # type: ignore[attr-defined]
            sys.modules[pkg_name] = pkg

    tools_mod = importlib.import_module(f"{pkg_name}.tools")
    comments_mod = importlib.import_module(f"{pkg_name}.core.comments")
    handshake_mod = importlib.import_module(f"{pkg_name}.core.handshake")
    safety_mod = importlib.import_module(f"{pkg_name}.core.safety")
    return tools_mod, comments_mod, handshake_mod, safety_mod


_tools_mod, _comments_mod, _handshake_mod, _safety_mod = _load_plugin_modules()


def _load_bootstrap_module() -> Any:
    try:
        from . import renderer_bootstrap as bootstrap_mod

        return bootstrap_mod
    except ImportError:
        bootstrap_path = _PLUGIN_ROOT / "dashboard" / "renderer_bootstrap.py"
        mod_name = f"{_safety_mod.__name__.rsplit('.', 2)[0]}.dashboard_renderer_bootstrap"
        spec = importlib.util.spec_from_file_location(mod_name, bootstrap_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load renderer_bootstrap from {bootstrap_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod


_bootstrap_mod = _load_bootstrap_module()
_RENDERER_BOOTSTRAP_CANDIDATES = _bootstrap_mod.default_dist_candidates(_PLUGIN_ROOT)


class _ImarkRoute(APIRoute):
    """Custom APIRoute that converts FastAPI/Pydantic 422 errors into 400 invalid_request without echoing input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except RequestValidationError as exc:
                fields: list[str] = []
                for err in exc.errors():
                    loc = err.get("loc") or ()
                    if len(loc) == 2 and loc[0] == "body" and isinstance(loc[1], int):
                        field_name = "body"
                    else:
                        parts = [str(part) for part in loc if part != "body"]
                        field_name = ".".join(parts) if parts else "body"
                    if field_name not in fields:
                        fields.append(field_name)
                field_list = ", ".join(fields) if fields else "request"
                return _error_response(
                    400,
                    "invalid_request",
                    f"Invalid request fields: {field_list}.",
                )

        return custom_route_handler


router = APIRouter(route_class=_ImarkRoute)

ALLOWED_IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024

_RENDERER_SHELL_CANDIDATES = (
    _PLUGIN_ROOT / "dashboard" / "renderer-shell.html",
    _PLUGIN_ROOT / "renderer" / "dist" / "shell.html",
)

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*(<[^>]+>|[^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)")
_HTML_IMAGE_RE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class StampPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    size: int
    mtime_ns: int
    mtime_ns_str: str | None = None


class PathPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str


class DocSavePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    text: str
    stamp: StampPayload


class CommentInsertPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    quote: str = ""
    body: str = ""
    color: str = "standard"
    afterLine: int = 0
    occurrence: int = 1
    author: str = ""
    scope: str = "block"
    stamp: StampPayload


class CommentUpdatePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    start: int
    end: int
    body: str
    color: str = "standard"
    stamp: StampPayload


class CommentRemovePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    start: int
    end: int
    stamp: StampPayload


class CommentResolvePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    lines: list[int] | None = None
    quotes: list[str] | None = None
    date: str | None = None
    stamp: StampPayload


class TaskTogglePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    line: int
    checked: bool
    stamp: StampPayload


class DocUndoPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    stamp: StampPayload


class ReviewDecidePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    nonce: str
    decision: Literal["approve", "request-changes"]
    sessionId: str | None = None
    path: str | None = None
    profile: str | None = None


class ReviewAcknowledgePayload(BaseModel):
    model_config = ConfigDict(strict=True)

    nonce: str
    sessionId: str | None = None
    profile: str | None = None


def _error_response(status_code: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error": error, "message": message},
    )


def _require_non_empty_path(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Path must be a non-empty string.")
    return raw_path


def _stamp_arg(stamp: StampPayload) -> dict[str, int]:
    mtime_ns = stamp.mtime_ns
    if stamp.mtime_ns_str is not None:
        if not re.fullmatch(r"[0-9]{1,20}", stamp.mtime_ns_str):
            raise ValueError("'stamp.mtime_ns_str' must be a non-negative ASCII integer string.")
        mtime_ns = int(stamp.mtime_ns_str)
    return {"size": stamp.size, "mtime_ns": mtime_ns}


def _serialize_stamp(stamp: Any) -> dict[str, Any]:
    d = stamp.to_dict()
    d["mtime_ns_str"] = str(d["mtime_ns"])
    return d


def _get_doc_lock(canonical: Path) -> threading.RLock:
    return _safety_mod.document_lock(canonical)


def _resolve_writable_canonical(raw_path: str) -> Path:
    path = _require_non_empty_path(raw_path)
    return _safety_mod.resolve_guarded_path(path, write=True)


def _require_existing_doc(canonical: Path) -> Path:
    if not canonical.exists():
        raise FileNotFoundError(str(canonical))
    return canonical


def _validate_color(color: str) -> str:
    if color != "standard" and color not in _comments_mod.NONSTANDARD_COLORS:
        raise ValueError(
            f"Invalid color {color!r}; expected 'standard' or one of {sorted(_comments_mod.NONSTANDARD_COLORS)}."
        )
    return color


def _handle_core_exception(exc: Exception) -> JSONResponse:
    if isinstance(exc, _safety_mod.SafetyError):
        return _error_response(
            403,
            "safety_denied",
            "Access denied by Hermes file safety policy.",
        )
    if isinstance(exc, (_safety_mod.FileChangedError, _comments_mod.UndoEmptyError)):
        code = "undo_empty" if isinstance(exc, _comments_mod.UndoEmptyError) else "file_changed"
        msg = (
            "No undo snapshots available for this document."
            if isinstance(exc, _comments_mod.UndoEmptyError)
            else "Document changed or vanished since it was last read."
        )
        return _error_response(409, code, msg)
    if isinstance(exc, _comments_mod.NotATaskError):
        return _error_response(400, "not_a_task", str(exc))
    if isinstance(exc, ValueError):
        return _error_response(400, "invalid_request", str(exc))
    if isinstance(exc, _safety_mod.UnreadableError):
        cause = exc.__cause__
        if isinstance(cause, FileNotFoundError) or getattr(cause, "errno", None) == errno.ENOENT:
            return _error_response(404, "not_found", "Document not found.")
        if isinstance(cause, PermissionError):
            return _error_response(403, "safety_denied", "Document is not readable.")
        return _error_response(400, "unreadable_file", "Document could not be decoded as UTF-8.")
    if isinstance(exc, FileNotFoundError):
        return _error_response(404, "not_found", "Document not found.")
    if isinstance(exc, _safety_mod.ImarkError):
        return _error_response(400, "imark_error", str(exc))
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOENT:
            return _error_response(404, "not_found", "Document not found.")
        if exc.errno in (errno.EACCES, errno.EPERM):
            return _error_response(403, "safety_denied", "Access denied.")
        return _error_response(400, "io_error", "File operation failed.")
    raise exc


def _extract_image_sources(markdown: str) -> list[str]:
    """Extract unique image target strings outside fenced code blocks."""
    lines = markdown.split("\n")
    fenced = _comments_mod._fenced_lines(lines)
    prose = "\n".join(line for idx, line in enumerate(lines) if idx not in fenced)
    seen: set[str] = set()
    sources: list[str] = []
    for match in _MD_IMAGE_RE.finditer(prose):
        raw = match.group(1).strip()
        if raw.startswith("<") and raw.endswith(">"):
            raw = raw[1:-1].strip()
        if raw and raw not in seen:
            seen.add(raw)
            sources.append(raw)
    for match in _HTML_IMAGE_RE.finditer(prose):
        raw = (match.group(1) or match.group(2) or "").strip()
        if raw and raw not in seen:
            seen.add(raw)
            sources.append(raw)
    return sources


def _is_relative_image_ref(src: str) -> bool:
    if not src or "\x00" in src:
        return False
    if src.startswith(("/", "\\", "~")):
        return False
    if _SCHEME_RE.match(src):
        return False
    return True


def _sniff_image_mime(data: bytes) -> str | None:
    """Sniff image MIME type from magic bytes; returns None if unrecognized."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return None


def _resolve_local_images(canonical_doc: Path, markdown: str) -> dict[str, str]:
    """Resolve relative images under Hermes read safety with MIME/size caps."""
    read_guard, _ = _safety_mod._get_file_safety_guards()
    doc_dir = canonical_doc.parent
    total_bytes = 0
    local_images: dict[str, str] = {}

    open_flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        open_flags |= os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW

    for raw_src in _extract_image_sources(markdown):
        if not _is_relative_image_ref(raw_src):
            continue

        clean_ref = unquote(raw_src.split("#", 1)[0].split("?", 1)[0]).strip()
        if not _is_relative_image_ref(clean_ref):
            continue

        if read_guard(raw_src) or read_guard(clean_ref):
            continue

        candidate = doc_dir / clean_ref
        abs_candidate = os.path.abspath(candidate)
        if read_guard(abs_candidate):
            continue
        abs_suffix = Path(abs_candidate).suffix.lower()
        if abs_suffix not in ALLOWED_IMAGE_MIMES:
            continue

        real_candidate = os.path.realpath(abs_candidate)
        if read_guard(real_candidate):
            continue
        real_suffix = Path(real_candidate).suffix.lower()
        if real_suffix not in ALLOWED_IMAGE_MIMES:
            continue

        mime = ALLOWED_IMAGE_MIMES[real_suffix]
        fd = -1
        try:
            fd = os.open(real_candidate, open_flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                continue
            if st.st_size > MAX_IMAGE_BYTES:
                continue
            if total_bytes + st.st_size > MAX_TOTAL_IMAGE_BYTES:
                continue
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(MAX_IMAGE_BYTES + 1)
        except OSError:
            continue
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if len(data) > MAX_IMAGE_BYTES or total_bytes + len(data) > MAX_TOTAL_IMAGE_BYTES:
            continue
        sniffed_mime = _sniff_image_mime(data)
        if sniffed_mime is None or sniffed_mime != mime:
            continue

        total_bytes += len(data)
        encoded = base64.b64encode(data).decode("ascii")
        local_images[raw_src] = f"data:{mime};base64,{encoded}"

    return local_images


def _build_decided_payload(req: Any, dec: Any, delivery_state: str) -> dict[str, Any]:
    return {
        "nonce": req.nonce,
        "file": str(req.target),
        "canonicalPath": str(req.canonical_path),
        "ephemeral": req.ephemeral,
        "sessionId": req.session_id,
        "profile": req.profile,
        "deliveryMode": _handshake_mod.effective_delivery_mode(req),
        "verdict": dec.verdict,
        "approved": dec.approved,
        "formattedPrompt": _handshake_mod.format_review_prompt(dec, req.target, tool_name="imark_review"),
        "notes": dec.notes,
        "decidedAt": dec.decided_at,
        "source": dec.source,
        "deliveryState": delivery_state,
    }


def _poll_and_broadcast_pending_reviews() -> list[dict[str, Any]]:
    newly_decided_payloads: list[dict[str, Any]] = []
    try:
        newly_decided = _handshake_mod.poll_pending_reviews()
    except Exception:
        return newly_decided_payloads
    for req, dec in newly_decided:
        payload = _build_decided_payload(req, dec, "decided")
        newly_decided_payloads.append(payload)
        _tools_mod._broadcast_event("review.decided", payload)
    return newly_decided_payloads


_WATCHER_LOCK = threading.Lock()
_WATCHER_STOP = threading.Event()
_WATCHER_THREAD: threading.Thread | None = None


def _review_watcher_loop() -> None:
    while not _WATCHER_STOP.is_set():
        _poll_and_broadcast_pending_reviews()
        try:
            has_pending = any(
                dec is None for _, dec in _handshake_mod.recover_reviews(include_decided=False)
            )
        except Exception:
            has_pending = False
        _WATCHER_STOP.wait(0.5 if has_pending else 2.0)


def start_review_watcher() -> None:
    """Start the background review poller if not disabled and not already running."""
    global _WATCHER_THREAD
    if os.environ.get("IMARK_DISABLE_WATCHER", "").strip() == "1":
        return
    with _WATCHER_LOCK:
        if _WATCHER_THREAD is not None and _WATCHER_THREAD.is_alive():
            return
        _WATCHER_STOP.clear()
        t = threading.Thread(target=_review_watcher_loop, name="imark-review-watcher", daemon=True)
        _WATCHER_THREAD = t
        t.start()


def stop_review_watcher(timeout: float = 2.0) -> None:
    """Stop the background review poller (used by tests and shutdown)."""
    global _WATCHER_THREAD
    with _WATCHER_LOCK:
        t = _WATCHER_THREAD
        _WATCHER_STOP.set()
        _WATCHER_THREAD = None
    if t is not None and t.is_alive():
        t.join(timeout=timeout)


def _find_active_review(canonical: Path) -> dict[str, Any] | None:
    canon_str = str(canonical)
    try:
        reviews = _handshake_mod.recover_reviews(include_decided=True)
    except (_handshake_mod.HandshakeError, OSError):
        return None

    for req, dec in reversed(reviews):
        if str(req.canonical_path) == canon_str:
            out: dict[str, Any] = {
                "nonce": req.nonce,
                "file": str(req.target),
                "canonicalPath": str(req.canonical_path),
                "ephemeral": req.ephemeral,
                "by": req.by,
                "at": req.at,
                "sessionId": req.session_id,
                "profile": req.profile,
                "deliveryMode": _handshake_mod.effective_delivery_mode(req),
                "status": "decided" if dec is not None else "pending",
                "deliveryState": "decided" if dec is not None else "pending",
                "verdict": dec.verdict if dec is not None else None,
            }
            if dec is not None:
                out["approved"] = dec.approved
                out["formattedPrompt"] = _handshake_mod.format_review_prompt(
                    dec, req.target, tool_name="imark_review"
                )
                out["notes"] = dec.notes
                out["decidedAt"] = dec.decided_at
                out["source"] = dec.source
            return out
    return None


@router.get("/health")
def get_health() -> dict[str, Any]:
    app_available = sys.platform == "darwin" and bool(_tools_mod._is_imark_app_installed())
    return {
        "ok": True,
        "platform": sys.platform,
        "appAvailable": app_available,
    }


@router.get("/renderer-shell", response_model=None)
def get_renderer_shell() -> dict[str, Any] | JSONResponse:
    for candidate in _RENDERER_SHELL_CANDIDATES:
        if candidate.is_file():
            try:
                return {"html": candidate.read_text(encoding="utf-8")}
            except OSError:
                break
    return _error_response(404, "renderer_not_shipped", "Imark renderer shell is not shipped yet.")


@router.post("/doc/stat", response_model=None)
def post_doc_stat(payload: PathPayload) -> dict[str, Any] | JSONResponse:
    try:
        path = _require_non_empty_path(payload.path)
        canonical = _safety_mod.resolve_guarded_path(path, write=False)
        try:
            st = os.lstat(canonical)
        except OSError as exc:
            raise _safety_mod.UnreadableError(f"Unable to stat '{canonical}': {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise _safety_mod.UnreadableError(f"Unable to read '{canonical}': target is not a regular file.")
        if st.st_nlink != 1:
            raise _safety_mod.SafetyError(
                f"Refusing to read '{canonical}': hardlinked file (st_nlink={st.st_nlink}) is not allowed."
            )
        stamp = _safety_mod.Stamp(size=st.st_size, mtime_ns=st.st_mtime_ns)
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "canonicalPath": str(canonical),
        "stamp": _serialize_stamp(stamp),
    }


@router.post("/doc/read", response_model=None)
def post_doc_read(payload: PathPayload) -> dict[str, Any] | JSONResponse:
    try:
        path = _require_non_empty_path(payload.path)
        canonical, content, _, stamp = _safety_mod.read_guarded_text(path)
        notes = _comments_mod.parse_notes(content)
        _poll_and_broadcast_pending_reviews()
        active_review = _find_active_review(canonical)
        local_images = _resolve_local_images(canonical, content)
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "canonicalPath": str(canonical),
        "content": content,
        "stamp": _serialize_stamp(stamp),
        "notes": notes,
        "activeReview": active_review,
        "localImages": local_images,
    }


@router.post("/doc/save", response_model=None)
def post_doc_save(payload: DocSavePayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.save_document(
                canonical,
                text=payload.text,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    _poll_and_broadcast_pending_reviews()
    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
    }


@router.post("/comment/insert", response_model=None)
def post_comment_insert(payload: CommentInsertPayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        color = _validate_color(payload.color)
        if payload.scope not in ("block", "file"):
            raise ValueError("'scope' must be 'block' or 'file'.")
        if payload.afterLine < 0:
            raise ValueError("'afterLine' must be >= 0.")
        if payload.occurrence < 1:
            raise ValueError("'occurrence' must be >= 1.")
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.insert_note(
                canonical,
                quote=payload.quote,
                body=payload.body,
                color=color,
                after_line=payload.afterLine,
                occurrence=payload.occurrence,
                author=payload.author,
                scope=payload.scope,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    _poll_and_broadcast_pending_reviews()
    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "index": res["index"],
    }


@router.post("/comment/update", response_model=None)
def post_comment_update(payload: CommentUpdatePayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        color = _validate_color(payload.color)
        if payload.start < 0 or payload.end < payload.start:
            raise ValueError("'start' must be >= 0 and 'end' must be >= 'start'.")
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.update_note(
                canonical,
                start=payload.start,
                end=payload.end,
                body=payload.body,
                color=color,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "updated": res["updated"],
    }


@router.post("/comment/remove", response_model=None)
def post_comment_remove(payload: CommentRemovePayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        if payload.start < 0 or payload.end < payload.start:
            raise ValueError("'start' must be >= 0 and 'end' must be >= 'start'.")
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.remove_note(
                canonical,
                start=payload.start,
                end=payload.end,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "removed": res["removed"],
    }


@router.post("/comment/resolve", response_model=None)
def post_comment_resolve(payload: CommentResolvePayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        zero_based_lines: list[int] | None = None
        if payload.lines is not None:
            zero_based_lines = []
            for line_num in payload.lines:
                if line_num < 1:
                    raise ValueError("Each entry in 'lines' must be a 1-based integer >= 1.")
                zero_based_lines.append(line_num - 1)
        if not zero_based_lines and not payload.quotes:
            raise ValueError("Provide at least one of 'lines' or 'quotes'.")
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.resolve_notes(
                canonical,
                lines=zero_based_lines,
                quotes=payload.quotes,
                date=payload.date,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "resolvedCount": res["resolved_count"],
        "resolvedLines": [idx + 1 for idx in res["resolved_lines"]],
    }


@router.post("/task/toggle", response_model=None)
def post_task_toggle(payload: TaskTogglePayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        if payload.line < 0:
            raise ValueError("'line' must be >= 0.")
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            res = _comments_mod.set_task(
                canonical,
                line=payload.line,
                checked=payload.checked,
                expected=_stamp_arg(payload.stamp),
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "line": res["line"],
        "checked": res["checked"],
    }


@router.post("/doc/undo", response_model=None)
def post_doc_undo(payload: DocUndoPayload) -> dict[str, Any] | JSONResponse:
    try:
        canonical = _resolve_writable_canonical(payload.path)
        expected_stamp = _safety_mod.coerce_stamp(_stamp_arg(payload.stamp))
        with _get_doc_lock(canonical):
            _require_existing_doc(canonical)
            _safety_mod.verify_stamp(canonical, expected_stamp)
            res = _comments_mod.undo(
                canonical,
                expected=None,
            )
    except Exception as exc:
        return _handle_core_exception(exc)

    return {
        "ok": True,
        "stamp": _serialize_stamp(res["stamp"]),
        "restored": res["restored"],
    }


@router.post("/app/open", response_model=None)
def post_app_open(payload: PathPayload) -> dict[str, Any] | JSONResponse:
    try:
        path = _require_non_empty_path(payload.path)
        canonical, _, _, _ = _safety_mod.read_guarded_text(path)
    except Exception as exc:
        return _handle_core_exception(exc)

    err_code, err_msg = _tools_mod._launch_imark_app(canonical)
    if err_code is not None:
        if err_code == "platform_unsupported":
            return _error_response(400, err_code, err_msg or "Native Imark.app requires macOS.")
        if err_code == "app_not_found":
            return _error_response(404, err_code, err_msg or "Imark.app is not installed.")
        return _error_response(500, err_code, err_msg or "Failed to launch Imark.app.")

    return {
        "ok": True,
        "opened": True,
        "target": "app",
    }


@router.get("/renderer-bootstrap", response_model=None)
def get_renderer_bootstrap() -> dict[str, Any] | JSONResponse:
    return _bootstrap_mod.load_renderer_bootstrap(_RENDERER_BOOTSTRAP_CANDIDATES, _error_response)


@router.get("/review/pending", response_model=None)
def get_review_pending(
    sessionId: str | None = None,
    path: str | None = None,
) -> dict[str, Any] | JSONResponse:
    start_review_watcher()
    _poll_and_broadcast_pending_reviews()

    canonical_filter: str | None = None
    if path is not None and path.strip():
        try:
            canonical_filter = str(_safety_mod.resolve_guarded_path(path.strip(), write=False))
        except Exception as exc:
            return _handle_core_exception(exc)

    try:
        items = _handshake_mod.recover_reviews(session_id=sessionId, include_decided=True)
    except Exception as exc:
        return _handle_core_exception(exc)

    reviews: list[dict[str, Any]] = []
    for req, dec in items:
        if canonical_filter is not None and str(req.canonical_path) != canonical_filter:
            continue
        if dec is not None:
            entry = _build_decided_payload(req, dec, "decided")
            entry["status"] = "decided"
        else:
            entry = {
                "nonce": req.nonce,
                "file": str(req.target),
                "canonicalPath": str(req.canonical_path),
                "ephemeral": req.ephemeral,
                "sessionId": req.session_id,
                "profile": req.profile,
                "deliveryMode": _handshake_mod.effective_delivery_mode(req),
                "by": req.by,
                "at": req.at,
                "status": "pending",
                "deliveryState": "pending",
            }
        reviews.append(entry)

    return {"ok": True, "reviews": reviews}


@router.post("/review/decide", response_model=None)
def post_review_decide(payload: ReviewDecidePayload) -> dict[str, Any] | JSONResponse:
    start_review_watcher()
    try:
        req, dec, delivery_state, newly_decided = _handshake_mod.record_review_decision(
            nonce=payload.nonce,
            decision=payload.decision,
            session_id=payload.sessionId,
            path=payload.path,
            profile=payload.profile,
        )
    except _handshake_mod.ReviewNotFoundError as exc:
        return _error_response(404, "review_not_found", str(exc))
    except _handshake_mod.VerdictConflictError as exc:
        return _error_response(409, "verdict_conflict", str(exc))
    except _handshake_mod.ReviewInactiveError as exc:
        return _error_response(409, "review_inactive", str(exc))
    except _handshake_mod.ReviewValidationError as exc:
        status_code = 403 if exc.code == "profile_mismatch" else 409
        return _error_response(status_code, exc.code, str(exc))
    except Exception as exc:
        return _handle_core_exception(exc)

    result = _build_decided_payload(req, dec, delivery_state)
    if newly_decided:
        _tools_mod._broadcast_event("review.decided", result)

    return {
        "ok": True,
        **result,
        "alreadyDecided": not newly_decided,
    }


@router.post("/review/acknowledge", response_model=None)
def post_review_acknowledge(payload: ReviewAcknowledgePayload) -> dict[str, Any] | JSONResponse:
    found = _handshake_mod.get_review_by_nonce(payload.nonce)
    if found is None:
        return _error_response(404, "review_not_found", f"Review {payload.nonce!r} was not found.")

    req, _, status = found
    expected_profile = req.profile or _handshake_mod.current_profile_name()
    if payload.profile is not None and payload.profile.strip() != expected_profile:
        return _error_response(
            403,
            "profile_mismatch",
            f"Review {req.nonce} belongs to profile {expected_profile!r}, not {payload.profile!r}.",
        )
    if payload.sessionId is not None and req.session_id is not None and payload.sessionId != req.session_id:
        return _error_response(
            409,
            "session_mismatch",
            f"Review {req.nonce} belongs to session {req.session_id!r}, not {payload.sessionId!r}.",
        )
    if status == "pending":
        return _error_response(409, "review_not_decided", f"Review {req.nonce} has not been decided yet.")
    if status in ("withdrawn", "superseded"):
        return _error_response(409, "review_inactive", f"Review {req.nonce} is {status}.")
    if status == "acknowledged":
        return {
            "ok": True,
            "nonce": req.nonce,
            "acknowledged": False,
            "alreadyAcknowledged": True,
            "deliveryState": "acknowledged",
        }

    acked = _handshake_mod.acknowledge_decision(req)
    return {
        "ok": True,
        "nonce": req.nonce,
        "acknowledged": bool(acked),
        "alreadyAcknowledged": not acked,
        "deliveryState": "acknowledged",
    }
