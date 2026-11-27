"""Native Imark review handshake and recoverable async session state.

Mirrors upstream migsilva89/imark (v0.8.0, ``Sources/Imark/Review.swift`` and
``agent/imark.mjs``) using ``core.comments`` and ``core.safety`` guards.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Any, Callable, Sequence, cast
import unicodedata

from .comments import OPEN_LINE, _attributes, format_notes, parse_notes
from .safety import (
    ImarkError,
    SafetyError,
    Stamp,
    read_guarded_text,
    resolve_guarded_path,
)

MAX_WAIT_SECONDS = 390.0
DEFAULT_POLL_SECONDS = 0.5
STALE_SWEEP_SECONDS = 48 * 60 * 60
MAX_NONCE_ATTEMPTS = 3

PENDING_FILE_RE = re.compile(r"^[0-9a-f]{12}(\.json|\.decision\.json|\.md)$")
_FRONTMATTER_RE = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")

APPROVE_WORDS = frozenset({"approve", "approved"})
REVISE_WORDS = frozenset({"revise", "revised"})
VERDICT_WORDS = APPROVE_WORDS | REVISE_WORDS

DECISION_FOOTER = (
    "\n---\n\n"
    "## Decision\n\n"
    "**Approve** and **Send Back**, at the top of the window, end this review.\n"
    "*Send Back* hands the agent everything you commented on; *Approve* lets it\n"
    "carry on.\n\n"
    "Comment wherever you like until then — nothing you write decides anything.\n\n"
    "If you are reading this in a build of Imark without those buttons, commenting on\n"
    "the word **approve** or the word **revise** does the same thing.\n"
)


class HandshakeError(ImarkError):
    """Raised when review registration, state persistence, or input fails."""


class ReviewNotFoundError(HandshakeError):
    """Raised when a review nonce does not exist."""


class ReviewInactiveError(HandshakeError):
    """Raised when a review is withdrawn or superseded."""


class VerdictConflictError(HandshakeError):
    """Raised when a repeated decision attempts to switch verdict."""


class ReviewValidationError(HandshakeError):
    """Raised when review profile, session, or path validation fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def current_profile_name() -> str:
    """Return the active Hermes profile name without hard-failing outside Hermes."""
    env_profile = os.environ.get("HERMES_PROFILE", "").strip()
    if env_profile:
        return env_profile
    try:
        from hermes_constants import get_hermes_home

        home = Path(os.fspath(get_hermes_home())).resolve()
        if home.parent.name == "profiles" and home.name:
            return home.name
    except Exception:
        pass
    return "default"


@dataclass(frozen=True)
class ReviewRequest:
    """Registered Imark review request."""

    nonce: str
    target: Path
    canonical_path: Path
    pending_file: Path
    decision_file: Path
    pending_dir: Path
    by: str
    at: str
    session_id: str | None = None
    profile: str | None = None
    delivery_mode: str = "tool"
    surface: str | None = None
    wait_deadline: float | None = None
    ephemeral: bool = False
    before_lines: tuple[str, ...] = ()
    source_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "nonce": self.nonce,
            "target": str(self.target),
            "canonical_path": str(self.canonical_path),
            "pending_file": str(self.pending_file),
            "decision_file": str(self.decision_file),
            "pending_dir": str(self.pending_dir),
            "by": self.by,
            "at": self.at,
            "session_id": self.session_id,
            "profile": self.profile,
            "delivery_mode": self.delivery_mode,
            "surface": self.surface,
            "wait_deadline": self.wait_deadline,
            "ephemeral": self.ephemeral,
            "before_lines": list(self.before_lines),
            "source_files": list(self.source_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewRequest:
        raw_mode = str(data.get("delivery_mode") or "tool")
        delivery_mode = raw_mode if raw_mode in ("async", "tool") else "tool"
        raw_surface = data.get("surface")
        surface = raw_surface.strip().lower() if isinstance(raw_surface, str) and raw_surface.strip() else None
        raw_deadline = data.get("wait_deadline")
        wait_deadline = (
            float(raw_deadline)
            if isinstance(raw_deadline, (int, float))
            and not isinstance(raw_deadline, bool)
            and math.isfinite(raw_deadline)
            else None
        )
        return cls(
            nonce=str(data["nonce"]),
            target=Path(str(data["target"])),
            canonical_path=Path(str(data["canonical_path"])),
            pending_file=Path(str(data["pending_file"])),
            decision_file=Path(str(data["decision_file"])),
            pending_dir=Path(str(data["pending_dir"])),
            by=str(data.get("by", "hermes")),
            at=str(data.get("at", "")),
            session_id=data.get("session_id"),
            profile=data.get("profile"),
            delivery_mode=delivery_mode,
            surface=surface,
            wait_deadline=wait_deadline,
            ephemeral=bool(data.get("ephemeral", False)),
            before_lines=tuple(str(x) for x in data.get("before_lines", ())),
            source_files=tuple(str(x) for x in data.get("source_files", ())),
        )


@dataclass(frozen=True)
class ReviewDecision:
    """Resolved Imark review verdict and filtered feedback notes."""

    approved: bool
    verdict: str
    decision: dict[str, Any]
    notes: list[dict[str, Any]]
    decided_at: str
    source: str
    nonce: str
    target: Path
    ephemeral: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "verdict": self.verdict,
            "decision": self.decision,
            "notes": self.notes,
            "decided_at": self.decided_at,
            "source": self.source,
            "nonce": self.nonce,
            "target": str(self.target),
            "ephemeral": self.ephemeral,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewDecision:
        return cls(
            approved=bool(data["approved"]),
            verdict=str(data["verdict"]),
            decision=dict(data.get("decision") or {}),
            notes=list(data.get("notes") or []),
            decided_at=str(data.get("decided_at", "")),
            source=str(data.get("source", "decision_file")),
            nonce=str(data.get("nonce", "")),
            target=Path(str(data.get("target", ""))),
            ephemeral=bool(data.get("ephemeral", False)),
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _get_plugin_data_dir(name: str = "imark") -> Path:
    mod = sys.modules.get("plugins.plugin_storage")
    if mod is None:
        try:
            import plugins.plugin_storage as mod  # type: ignore[no-redef]
        except ImportError as exc:
            raise HandshakeError(f"plugins.plugin_storage is unavailable: {exc}") from exc
    fn = getattr(mod, "plugin_data_dir", None)
    if not callable(fn):
        raise HandshakeError("plugins.plugin_storage is missing plugin_data_dir")
    typed_fn = cast(Callable[[str], "os.PathLike[str] | str"], fn)
    return Path(os.fspath(typed_fn(name)))


def default_pending_dir() -> Path:
    """Return ``IMARK_PENDING_DIR`` if set and non-empty, else ``~/.imark/pending``."""
    env_dir = os.environ.get("IMARK_PENDING_DIR", "").strip()
    if env_dir:
        return Path(os.path.expanduser(env_dir))
    return Path.home() / ".imark" / "pending"


def _sweep_stale_pending(dir_path: Path, *, now: float | None = None) -> None:
    """Remove only matching ``<12-hex>(.json|.decision.json|.md)`` files older than 48h."""
    cutoff = (time.time() if now is None else now) - STALE_SWEEP_SECONDS
    try:
        entries = os.listdir(dir_path)
    except OSError:
        return
    for name in entries:
        if not PENDING_FILE_RE.fullmatch(name):
            continue
        candidate = dir_path / name
        try:
            st = os.stat(candidate, follow_symlinks=False)
            if not os.path.isfile(candidate) and not os.path.islink(candidate):
                continue
            if st.st_mtime < cutoff:
                os.unlink(candidate)
        except OSError:
            pass


def _prepare_pending_dir(pending_dir: str | os.PathLike[str] | None = None) -> Path:
    dir_path = (
        Path(os.path.expanduser(os.fspath(pending_dir)))
        if pending_dir is not None
        else default_pending_dir()
    )
    dir_path.mkdir(parents=True, exist_ok=True)
    _sweep_stale_pending(dir_path)
    return dir_path


def _forget_earlier_requests(dir_path: Path, target_canonical: Path) -> None:
    """Remove older ``<nonce>.json`` and ``<nonce>.decision.json`` for same realpath."""
    resolved = str(target_canonical)
    try:
        entries = os.listdir(dir_path)
    except OSError:
        return
    for name in entries:
        if not name.endswith(".json") or name.endswith(".decision.json"):
            continue
        req_file = dir_path / name
        try:
            raw = req_file.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        file_val = payload.get("file")
        if not isinstance(file_val, str) or not file_val:
            continue
        try:
            if os.path.realpath(file_val) != resolved:
                continue
        except OSError:
            continue
        stem = name[: -len(".json")]
        for victim in (req_file, dir_path / f"{stem}.decision.json"):
            try:
                os.unlink(victim)
            except OSError:
                pass


def _exclusive_create_text(path: Path, text: str) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o644)
    try:
        data = text.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path: str | None = None
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd: int | None = None
        for _ in range(32):
            candidate = str(path.parent / f".{path.name}.{os.urandom(8).hex()}.tmp")
            try:
                fd = os.open(candidate, flags, 0o644)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise HandshakeError(f"Unable to create temporary state file in '{path.parent}'")
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
        tmp_path = None
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _load_state_unlocked(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"version": 1, "reviews": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"version": 1, "reviews": {}}
    if not isinstance(data, dict) or not isinstance(data.get("reviews"), dict):
        return {"version": 1, "reviews": {}}
    return data


def _with_state_lock(fn: Callable[[dict[str, Any], Path], Any]) -> Any:
    data_dir = _get_plugin_data_dir("imark")
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "reviews.lock"
    state_path = data_dir / "reviews.json"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state_unlocked(state_path)
            return fn(state, state_path)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def embed(text: str) -> str:
    """Fence YAML frontmatter so embedded documents do not create setext headings."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return text
    return f"```yaml\n{match.group(1)}\n```\n\n{text[match.end():]}"


def opening_lines(source: str) -> list[str]:
    """Return every line in ``source`` that opens an ``<!-- imark`` note."""
    return [line for line in source.split("\n") if OPEN_LINE.search(line)]


def fold_verdict_word(value: str) -> str:
    """Normalize a quote for verdict matching (NFD strip combining marks, alnum lowercase)."""
    nfd = unicodedata.normalize("NFD", value)
    stripped = "".join(ch for ch in nfd if not ("\u0300" <= ch <= "\u036f"))
    return _NON_ALNUM_RE.sub("", stripped.lower())


def is_verdict_word(note: dict[str, Any]) -> bool:
    """Return True if ``note`` quotes a normalized verdict word."""
    return fold_verdict_word(str(note.get("quote", ""))) in VERDICT_WORDS


def written_since(before_lines: Sequence[str], notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return notes written since review opened using multiset key ``(quote, by, at)``."""
    left: Counter[tuple[str, str, str]] = Counter()
    for line in before_lines:
        attrs = _attributes(line)
        left[(attrs.get("quote", ""), attrs.get("by", ""), attrs.get("at", ""))] += 1

    new_notes: list[dict[str, Any]] = []
    for note in notes:
        key = (str(note.get("quote", "")), str(note.get("by", "")), str(note.get("at", "")))
        if left[key] > 0:
            left[key] -= 1
        else:
            new_notes.append(note)
    return new_notes


def _find_verdict_note(notes: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]] | None:
    for note in notes:
        word = fold_verdict_word(str(note.get("quote", "")))
        if word in APPROVE_WORDS:
            return True, note
        if word in REVISE_WORDS:
            return False, note
    return None


def _feedback_notes(notes: list[dict[str, Any]], *, exclude_note: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [
        n
        for n in notes
        if n is not exclude_note and not is_verdict_word(n) and not n.get("resolved")
    ]


def _build_ephemeral_markdown(*, title: str, body: str, at_iso: str, by: str) -> str:
    front = "\n".join(
        [
            "---",
            "imark: review",
            f"title: {json.dumps(title)}",
            f"date: {at_iso}",
            f"by: {json.dumps(by, ensure_ascii=False)}",
            "---",
            "",
            "",
        ]
    )
    return f"{front}{body}\n{DECISION_FOOTER}"


def request_review(
    path: str | os.PathLike[str] | Sequence[str | os.PathLike[str]] | None = None,
    *,
    content: str | None = None,
    title: str | None = None,
    pending_dir: str | os.PathLike[str] | None = None,
    by: str = "hermes",
    session_id: str | None = None,
    profile: str | None = None,
    delivery_mode: str = "tool",
    surface: str | None = None,
    wait_deadline: float | None = None,
) -> ReviewRequest:
    """Register an Imark review request and persist recoverable state.

    - Single document path: reviewed in place after guarded read.
    - Multiple document paths or ``content`` string: writes ephemeral
      ``<nonce>.md`` with ``imark: review`` frontmatter and ``## Decision`` footer.
    """
    if delivery_mode not in ("async", "tool"):
        raise HandshakeError(f"Invalid delivery_mode {delivery_mode!r}; expected 'async' or 'tool'.")
    if path is not None and content is not None:
        raise HandshakeError("Pass either 'path' or 'content', not both.")
    if path is None and content is None:
        raise HandshakeError("Either 'path' or 'content' is required.")

    dir_path = _prepare_pending_dir(pending_dir)
    at_iso = _utc_now_iso()

    ephemeral = False
    source_files: tuple[str, ...] = ()
    ephemeral_body: str | None = None
    ephemeral_title: str = title or "Review — note"
    before: list[str] = []
    target_abs: Path | None = None
    target_canonical: Path | None = None

    if content is not None:
        if not isinstance(content, str) or not content.strip():
            raise HandshakeError("Review content must be a non-empty string.")
        ephemeral = True
        ephemeral_body = content
    else:
        if isinstance(path, (str, os.PathLike)):
            paths: list[str | os.PathLike[str]] = [path]
        else:
            paths = list(path)  # type: ignore[arg-type]
        if not paths:
            raise HandshakeError("At least one path is required.")

        if len(paths) == 1:
            raw_target = os.path.abspath(os.path.expanduser(os.fspath(paths[0])))
            canonical, text, _, _ = read_guarded_text(paths[0])
            target_abs = Path(raw_target)
            target_canonical = canonical
            before = opening_lines(text)
            source_files = (str(canonical),)
            _forget_earlier_requests(dir_path, target_canonical)
        else:
            sections: list[str] = []
            resolved_sources: list[str] = []
            for p in paths:
                canonical, text, _, _ = read_guarded_text(p)
                resolved_sources.append(str(canonical))
                sections.append(f"# {os.fspath(p)}\n\n{embed(text)}")
            ephemeral = True
            ephemeral_body = "\n\n---\n\n".join(sections)
            if title is None:
                ephemeral_title = f"Review — {Path(os.fspath(paths[0])).stem}"
            source_files = tuple(resolved_sources)

    created_nonce: str | None = None
    pending_file: Path | None = None
    decision_file: Path | None = None
    ephemeral_path: Path | None = None

    for _ in range(MAX_NONCE_ATTEMPTS):
        nonce = secrets.token_hex(6)
        cand_pending = dir_path / f"{nonce}.json"
        cand_decision = dir_path / f"{nonce}.decision.json"
        cand_md = dir_path / f"{nonce}.md" if ephemeral else None
        md_created_by_us = False

        try:
            if cand_md is not None:
                assert ephemeral_body is not None
                md_text = _build_ephemeral_markdown(
                    title=ephemeral_title,
                    body=ephemeral_body,
                    at_iso=at_iso,
                    by=by,
                )
                _exclusive_create_text(cand_md, md_text)
                md_created_by_us = True
                target_for_payload = os.path.abspath(cand_md)
            else:
                target_for_payload = str(target_abs)

            req_payload = {
                "file": target_for_payload,
                "at": at_iso,
                "by": by,
            }
            _exclusive_create_text(cand_pending, json.dumps(req_payload, indent=2) + "\n")
            created_nonce = nonce
            pending_file = cand_pending
            decision_file = cand_decision
            ephemeral_path = cand_md
            break
        except FileExistsError:
            if md_created_by_us and cand_md is not None:
                try:
                    os.unlink(cand_md)
                except OSError:
                    pass
            continue

    if created_nonce is None or pending_file is None or decision_file is None:
        raise HandshakeError("could not register the review")

    if ephemeral_path is not None:
        target_abs = Path(os.path.abspath(ephemeral_path))
        target_canonical = Path(os.path.realpath(ephemeral_path))
        before = opening_lines(ephemeral_path.read_text(encoding="utf-8"))

    assert target_abs is not None and target_canonical is not None

    active_profile = profile.strip() if isinstance(profile, str) and profile.strip() else current_profile_name()
    clean_surface = surface.strip().lower() if isinstance(surface, str) and surface.strip() else None
    clean_deadline = (
        float(wait_deadline)
        if isinstance(wait_deadline, (int, float))
        and not isinstance(wait_deadline, bool)
        and math.isfinite(wait_deadline)
        else None
    )

    req = ReviewRequest(
        nonce=created_nonce,
        target=target_abs,
        canonical_path=target_canonical,
        pending_file=pending_file,
        decision_file=decision_file,
        pending_dir=dir_path,
        by=by,
        at=at_iso,
        session_id=session_id,
        profile=active_profile,
        delivery_mode=delivery_mode,
        surface=clean_surface,
        wait_deadline=clean_deadline,
        ephemeral=ephemeral,
        before_lines=tuple(before),
        source_files=source_files,
    )

    def _persist(state: dict[str, Any], state_path: Path) -> None:
        reviews = state["reviews"]
        canon_str = str(req.canonical_path)
        for existing_nonce, entry in list(reviews.items()):
            if (
                isinstance(entry, dict)
                and entry.get("status") == "pending"
                and entry.get("canonical_path") == canon_str
            ):
                entry["status"] = "superseded"
                entry["superseded_by"] = req.nonce
        reviews[req.nonce] = {
            "status": "pending",
            "request": req.to_dict(),
            "canonical_path": canon_str,
            "session_id": req.session_id,
            "profile": req.profile,
            "created_at": req.at,
            "decision": None,
        }
        _atomic_write_json(state_path, state)

    _with_state_lock(_persist)
    return req


_UNSET = object()


def effective_delivery_mode(request: ReviewRequest, *, now: float | None = None) -> str:
    """Return 'async' or 'tool', promoting expired Desktop 'tool' waits to 'async'."""
    if request.delivery_mode == "async":
        return "async"
    if request.surface == "desktop" and request.wait_deadline is not None:
        current = time.time() if now is None else float(now)
        if current >= request.wait_deadline:
            return "async"
    return request.delivery_mode


def set_delivery_mode(
    request: ReviewRequest,
    delivery_mode: str,
    *,
    wait_deadline: float | None | object = _UNSET,
    surface: str | None | object = _UNSET,
) -> ReviewRequest:
    """Update and persist ``delivery_mode`` ('async' or 'tool') for an active review."""
    if delivery_mode not in ("async", "tool"):
        raise HandshakeError(f"Invalid delivery_mode {delivery_mode!r}; expected 'async' or 'tool'.")

    def _update(state: dict[str, Any], state_path: Path) -> ReviewRequest:
        entry = state["reviews"].get(request.nonce)
        if isinstance(entry, dict) and isinstance(entry.get("request"), dict):
            entry["request"]["delivery_mode"] = delivery_mode
            if wait_deadline is not _UNSET:
                entry["request"]["wait_deadline"] = (
                    float(wait_deadline)
                    if isinstance(wait_deadline, (int, float))
                    and not isinstance(wait_deadline, bool)
                    and math.isfinite(wait_deadline)
                    else None
                )
            elif delivery_mode == "async":
                entry["request"]["wait_deadline"] = None
            if surface is not _UNSET:
                entry["request"]["surface"] = (
                    surface.strip().lower()
                    if isinstance(surface, str) and surface.strip()
                    else None
                )
            _atomic_write_json(state_path, state)
            return ReviewRequest.from_dict(entry["request"])
        return request

    return _with_state_lock(_update)


def _read_decision_file(decision_file: Path) -> dict[str, Any] | None:
    try:
        raw = decision_file.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    verdict = data.get("decision")
    if verdict not in ("approve", "request-changes"):
        return None
    return data


def _read_target_notes(request: ReviewRequest) -> list[dict[str, Any]] | None:
    try:
        if request.ephemeral:
            resolved = resolve_guarded_path(request.target, write=False)
            text = resolved.read_text(encoding="utf-8")
        else:
            _, text, _, _ = read_guarded_text(request.target)
    except (OSError, UnicodeDecodeError, ImarkError, SafetyError):
        return None
    return parse_notes(text)


def _probe_decision_unlocked(
    request: ReviewRequest,
    *,
    check_source: bool = True,
) -> ReviewDecision | None:
    # 1. Native <nonce>.decision.json
    answer = _read_decision_file(request.decision_file)
    if answer is not None:
        all_notes = _read_target_notes(request)
        if all_notes is None:
            return None
        verdict = str(answer["decision"])
        approved = verdict == "approve"
        decided_at = str(answer.get("at") or _utc_now_iso())
        return ReviewDecision(
            approved=approved,
            verdict=verdict,
            decision={"body": ""},
            notes=_feedback_notes(all_notes),
            decided_at=decided_at,
            source="decision_file",
            nonce=request.nonce,
            target=request.target,
            ephemeral=request.ephemeral,
        )

    # 2. In-file verdict note written since review opened
    if not check_source:
        return None
    all_notes = _read_target_notes(request)
    if not all_notes:
        return None
    new_notes = written_since(request.before_lines, all_notes)
    decided = _find_verdict_note(new_notes)
    if decided is None:
        return None
    approved, verdict_note = decided
    return ReviewDecision(
        approved=approved,
        verdict="approve" if approved else "request-changes",
        decision=verdict_note,
        notes=_feedback_notes(all_notes, exclude_note=verdict_note),
        decided_at=str(verdict_note.get("at") or _utc_now_iso()),
        source="in_file_note",
        nonce=request.nonce,
        target=request.target,
        ephemeral=request.ephemeral,
    )


def consume_decision(
    request: ReviewRequest,
    *,
    _check_source: bool = True,
) -> ReviewDecision | None:
    """Check for a review decision and persist it without discarding before ack.

    Returns ``ReviewDecision`` if decided (including idempotent re-reads of an
    unacknowledged decision), or ``None`` if still pending or already acknowledged.
    """
    def _step(state: dict[str, Any], state_path: Path) -> ReviewDecision | None:
        reviews = state["reviews"]
        entry = reviews.get(request.nonce)
        if isinstance(entry, dict):
            status = entry.get("status")
            if status in ("acknowledged", "withdrawn", "superseded"):
                return None
            if status == "decided" and isinstance(entry.get("decision"), dict):
                return ReviewDecision.from_dict(entry["decision"])

        result = _probe_decision_unlocked(request, check_source=_check_source)
        if result is None:
            return None

        if isinstance(entry, dict):
            entry["status"] = "decided"
            entry["decision"] = result.to_dict()
            entry["decided_at"] = result.decided_at
        else:
            reviews[request.nonce] = {
                "status": "decided",
                "request": request.to_dict(),
                "canonical_path": str(request.canonical_path),
                "session_id": request.session_id,
                "created_at": request.at,
                "decided_at": result.decided_at,
                "decision": result.to_dict(),
            }
        _atomic_write_json(state_path, state)
        return result

    return _with_state_lock(_step)


def acknowledge_decision(request: ReviewRequest) -> bool:
    """Acknowledge delivery of a decided review and clean up handshake files.

    Returns ``True`` if this call transitioned ``decided -> acknowledged``, or
    ``False`` if the review was already acknowledged, withdrawn, or still pending.
    Ephemeral ``.md`` files are removed on ``approve`` and kept on ``request-changes``
    so the agent can inspect the annotated document.
    """
    decision_holder: list[dict[str, Any]] = []

    def _ack(state: dict[str, Any], state_path: Path) -> bool:
        entry = state["reviews"].get(request.nonce)
        if not isinstance(entry, dict) or entry.get("status") != "decided":
            return False
        dec = entry.get("decision")
        if isinstance(dec, dict):
            decision_holder.append(dec)
        entry["status"] = "acknowledged"
        entry["acknowledged_at"] = _utc_now_iso()
        _atomic_write_json(state_path, state)
        return True

    acked = _with_state_lock(_ack)
    if not acked:
        return False

    for p in (request.pending_file, request.decision_file):
        try:
            os.unlink(p)
        except OSError:
            pass

    if request.ephemeral and decision_holder and decision_holder[0].get("approved"):
        try:
            os.unlink(request.target)
        except OSError:
            pass

    return True


def withdraw(request: ReviewRequest) -> None:
    """Withdraw a pending review and remove its handshake files."""
    victims = [request.pending_file, request.decision_file]
    if request.ephemeral:
        victims.append(request.target)
    for p in victims:
        try:
            os.unlink(p)
        except OSError:
            pass

    def _mark(state: dict[str, Any], state_path: Path) -> None:
        entry = state["reviews"].get(request.nonce)
        if isinstance(entry, dict) and entry.get("status") in ("pending", "decided"):
            entry["status"] = "withdrawn"
            entry["withdrawn_at"] = _utc_now_iso()
            _atomic_write_json(state_path, state)

    _with_state_lock(_mark)


def wait_for_decision(
    request: ReviewRequest,
    *,
    timeout_s: float = MAX_WAIT_SECONDS,
    poll_s: float = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> ReviewDecision | None:
    """Poll ``request`` up to ``min(timeout_s, 390.0)`` seconds at ``poll_s`` intervals.

    Timeout returns ``None`` and leaves the pending request and persisted state
    intact for later recovery.
    """
    now_fn = time.monotonic if clock is None else clock
    do_sleep = time.sleep if sleep_fn is None else sleep_fn
    bounded_timeout = min(max(0.0, float(timeout_s)), MAX_WAIT_SECONDS)
    poll_interval = max(0.0, float(poll_s))

    started = now_fn()
    seen_stamp: Stamp | None = None

    while True:
        current_stamp = Stamp.of(request.canonical_path)
        source_changed = current_stamp != seen_stamp
        if source_changed:
            seen_stamp = current_stamp

        result = consume_decision(request, _check_source=source_changed)
        if result is not None:
            return result

        elapsed = now_fn() - started
        if elapsed >= bounded_timeout:
            return None

        remaining = bounded_timeout - elapsed
        step = min(poll_interval, remaining) if poll_interval > 0 else remaining
        do_sleep(step)


def recover_reviews(
    *,
    session_id: str | None = None,
    include_decided: bool = True,
) -> list[tuple[ReviewRequest, ReviewDecision | None]]:
    """Recover pending (and optionally unacknowledged decided) reviews from ``plugin_data_dir``."""
    def _read(state: dict[str, Any], _state_path: Path) -> list[tuple[ReviewRequest, ReviewDecision | None]]:
        recovered: list[tuple[ReviewRequest, ReviewDecision | None]] = []
        for entry in state["reviews"].values():
            if not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if status != "pending" and not (include_decided and status == "decided"):
                continue
            if session_id is not None and entry.get("session_id") != session_id:
                continue
            req_data = entry.get("request")
            if not isinstance(req_data, dict):
                continue
            req = ReviewRequest.from_dict(req_data)
            dec_data = entry.get("decision")
            dec = ReviewDecision.from_dict(dec_data) if isinstance(dec_data, dict) else None
            recovered.append((req, dec))
        return recovered

    return _with_state_lock(_read)


def send_back_feedback(
    result: ReviewDecision | dict[str, Any],
    file: str | os.PathLike[str],
    tool_name: str = "imark_review",
) -> str:
    """Format the upstream 6-step ``sendBackFeedback`` directive with ambiguity/orphan warnings."""
    if isinstance(result, ReviewDecision):
        decision_body = str(result.decision.get("body") or "")
        notes = result.notes
    else:
        decision_body = str((result.get("decision") or {}).get("body") or "")
        notes = list(result.get("notes") or [])

    return "\n".join(
        [
            "THE REVIEWER DID NOT APPROVE THIS. Do not rewrite anything yet.",
            "",
            "Work through this in order. Do not skip to the last step.",
            "",
            "1. Read every note below. Open the annotated document when a note needs the",
            f"   text around it: {os.fspath(file)}",
            "2. Before changing anything, reply to the reviewer. Take the notes one at a",
            "   time, quote the words each is attached to, and say what you understood and",
            "   what you intend to do about it.",
            "3. If a note is ambiguous, if two of them pull in different directions, or if",
            "   acting on one would break something else — ask. Put the questions in that",
            "   same message, together. Do not guess, and do not decide for the reviewer.",
            "4. If you think a note is wrong, say so and say why. Do not drop it in silence,",
            "   and do not quietly do something you believe is a mistake.",
            "5. When you act on a note, mark it done instead of deleting it: add",
            '   resolved="<date>" to its opening `<!-- imark` line. The note is the',
            "   reviewer's record of what was asked; resolved is yours of having done it.",
            "6. Only once every note is answered, and any question you asked has an answer,",
            f"   rewrite and call {tool_name} again.",
            "",
            "Two things that are not negotiable: do not resubmit the same thing unchanged,",
            "and treat a note marked orphan as having lost its anchor — the paragraph above",
            "it is not reliably what it refers to, so ask instead of assuming.",
            "",
            decision_body,
            "",
            format_notes(notes),
        ]
    )


def approved_feedback(
    result: ReviewDecision | dict[str, Any],
    file: str | os.PathLike[str],
) -> str:
    """Format the approval prompt including any active notes and orphan warning."""
    if isinstance(result, ReviewDecision):
        notes = result.notes
    else:
        notes = list(result.get("notes") or [])

    file_str = os.fspath(file)
    lines = [
        f"THE REVIEWER APPROVED THIS DOCUMENT: {file_str}",
        "",
        "You may proceed.",
    ]
    if notes:
        lines.extend(
            [
                "",
                "Active notes were also left on the document — review them before proceeding.",
                "Treat any note marked orphan as having lost its anchor — the paragraph above",
                "it is not reliably what it refers to, so ask instead of assuming.",
                "Do not delete reviewer notes; stamp resolved=\"<date>\" once addressed.",
                "",
                format_notes(notes),
            ]
        )
    else:
        lines.extend(
            [
                "",
                "No active notes. (Note: any note marked orphan has lost its anchor; ask instead of assuming.)",
            ]
        )
    return "\n".join(lines)


def format_review_prompt(
    result: ReviewDecision | dict[str, Any],
    file: str | os.PathLike[str],
    tool_name: str = "imark_review",
) -> str:
    """Format the prompt delivered to the agent session for an approved or send-back decision."""
    approved = result.approved if isinstance(result, ReviewDecision) else bool(result.get("approved"))
    if approved:
        return approved_feedback(result, file)
    return send_back_feedback(result, file, tool_name=tool_name)


def get_review_by_nonce(nonce: str) -> tuple[ReviewRequest, ReviewDecision | None, str] | None:
    """Return ``(request, decision, status)`` for ``nonce`` if present in persisted state."""
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{12}", nonce):
        return None

    def _read(state: dict[str, Any], _state_path: Path) -> tuple[ReviewRequest, ReviewDecision | None, str] | None:
        entry = state["reviews"].get(nonce)
        if not isinstance(entry, dict):
            return None
        req_data = entry.get("request")
        if not isinstance(req_data, dict):
            return None
        req = ReviewRequest.from_dict(req_data)
        dec_data = entry.get("decision")
        dec = ReviewDecision.from_dict(dec_data) if isinstance(dec_data, dict) else None
        status = str(entry.get("status") or "pending")
        return req, dec, status

    return _with_state_lock(_read)


def record_review_decision(
    *,
    nonce: str,
    decision: str,
    session_id: str | None = None,
    path: str | os.PathLike[str] | None = None,
    profile: str | None = None,
    by: str = "hermes",
) -> tuple[ReviewRequest, ReviewDecision, str, bool]:
    """Validate and atomically record a native-compatible review decision.

    Returns ``(request, decision, delivery_state, newly_decided)``.
    Does not delete pending files or acknowledge delivery.
    """
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{12}", nonce):
        raise ReviewNotFoundError("Invalid review nonce.")
    if decision not in ("approve", "request-changes"):
        raise HandshakeError(f"Invalid decision {decision!r}; expected 'approve' or 'request-changes'.")

    def _decide(state: dict[str, Any], state_path: Path) -> tuple[ReviewRequest, ReviewDecision, str, bool]:
        entry = state["reviews"].get(nonce)
        if not isinstance(entry, dict) or not isinstance(entry.get("request"), dict):
            raise ReviewNotFoundError(f"Review {nonce!r} was not found.")

        status = str(entry.get("status") or "pending")
        if status in ("withdrawn", "superseded"):
            raise ReviewInactiveError(f"Review {nonce!r} is {status} and can no longer be decided.")

        req = ReviewRequest.from_dict(entry["request"])

        expected_profile = req.profile or current_profile_name()
        if profile is not None:
            clean_profile = profile.strip()
            if clean_profile != expected_profile:
                raise ReviewValidationError(
                    "profile_mismatch",
                    f"Review {nonce} belongs to profile {expected_profile!r}, not {clean_profile!r}.",
                )

        if session_id is not None and req.session_id is not None and session_id != req.session_id:
            raise ReviewValidationError(
                "session_mismatch",
                f"Review {nonce} belongs to session {req.session_id!r}, not {session_id!r}.",
            )

        if path is not None:
            resolved_input = resolve_guarded_path(path, write=False)
            if str(resolved_input) != str(req.canonical_path):
                raise ReviewValidationError(
                    "path_mismatch",
                    f"Review {nonce} targets {req.canonical_path}, not {resolved_input}.",
                )

        if status in ("decided", "acknowledged"):
            dec_data = entry.get("decision")
            if not isinstance(dec_data, dict):
                raise HandshakeError(f"Review {nonce} is {status} but missing decision payload.")
            existing_dec = ReviewDecision.from_dict(dec_data)
            if existing_dec.verdict != decision:
                raise VerdictConflictError(
                    f"Review {nonce} was already decided as {existing_dec.verdict!r} and cannot switch to {decision!r}."
                )
            delivery_state = "acknowledged" if status == "acknowledged" else "decided"
            return req, existing_dec, delivery_state, False

        # Validate target file readability and parse notes before recording
        all_notes = _read_target_notes(req)
        if all_notes is None:
            raise HandshakeError(f"Review target '{req.target}' is unreadable or failed safety checks.")

        # Respect native <nonce>.decision.json if already written concurrently
        existing_native = _read_decision_file(req.decision_file)
        if existing_native is not None:
            native_verdict = str(existing_native["decision"])
            if native_verdict != decision:
                raise VerdictConflictError(
                    f"Review {nonce} was already decided natively as {native_verdict!r} and cannot switch to {decision!r}."
                )
            decided_at = str(existing_native.get("at") or _utc_now_iso())
        else:
            decided_at = _utc_now_iso()
            _atomic_write_json(
                req.decision_file,
                {
                    "decision": decision,
                    "at": decided_at,
                    "by": by,
                },
            )

        approved = decision == "approve"
        result = ReviewDecision(
            approved=approved,
            verdict=decision,
            decision={"body": "", "by": by},
            notes=_feedback_notes(all_notes),
            decided_at=decided_at,
            source="decision_file",
            nonce=req.nonce,
            target=req.target,
            ephemeral=req.ephemeral,
        )
        entry["status"] = "decided"
        entry["decision"] = result.to_dict()
        entry["decided_at"] = decided_at
        _atomic_write_json(state_path, state)
        return req, result, "decided", True

    return _with_state_lock(_decide)


def poll_pending_reviews() -> list[tuple[ReviewRequest, ReviewDecision]]:
    """Check all pending reviews for native ``.decision.json`` or in-file verdict notes.

    Returns only reviews that transitioned ``pending -> decided`` during this call.
    """
    pending_reqs = [req for req, dec in recover_reviews(include_decided=False) if dec is None]
    newly_decided: list[tuple[ReviewRequest, ReviewDecision]] = []

    for req in pending_reqs:
        def _probe_and_transition(state: dict[str, Any], state_path: Path) -> ReviewDecision | None:
            entry = state["reviews"].get(req.nonce)
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                return None
            result = _probe_decision_unlocked(req, check_source=True)
            if result is None:
                return None
            entry["status"] = "decided"
            entry["decision"] = result.to_dict()
            entry["decided_at"] = result.decided_at
            _atomic_write_json(state_path, state)
            return result

        try:
            dec = _with_state_lock(_probe_and_transition)
        except (HandshakeError, SafetyError, OSError):
            continue
        if dec is not None:
            newly_decided.append((req, dec))

    return newly_decided
