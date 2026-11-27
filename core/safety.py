"""Guarded, optimistic-stamp atomic file I/O for hermes-imark.

Enforces:
- Strict ``.md`` / ``.markdown`` extension allowlist (on both input and canonical paths).
- Public ``agent.file_safety`` read/write guards on absolute and real paths.
- Symlink-safe atomic replacement (operates on the resolved canonical target so
  symlinks are never replaced with regular files, and protected targets cannot
  be reached through symlinks).
- Immutable ``Stamp(size, mtime_ns)`` optimistic concurrency check before write
  and rechecked immediately prior to ``os.replace``.

Note on concurrency:
    Optimistic ``stat`` checking is NOT a cross-process lock and does NOT
    provide kernel/hardware compare-and-swap (CAS). Rechecking immediately before
    ``os.replace`` narrows the window, but a TOCTOU race remains between the
    final ``stat`` and ``os.replace`` (as well as same-size, same-``mtime_ns``
    modifications).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import stat
import sys
import threading
from typing import Any, Callable, Union, cast
import unicodedata


ALLOWED_EXTENSIONS = frozenset({".md", ".markdown"})
UTF8_BOM = b"\xef\xbb\xbf"


class ImarkError(Exception):
    """Base error for hermes-imark core operations."""


class SafetyError(ImarkError, PermissionError):
    """Raised when a path fails extension or ``agent.file_safety`` checks."""


class FileChangedError(ImarkError):
    """Raised when a file's stamp changed or the file vanished (``fileChanged``)."""

    code = "fileChanged"


class UnreadableError(ImarkError):
    """Raised when a target file cannot be read or decoded as UTF-8."""


@dataclass(frozen=True)
class Stamp:
    """Immutable file identity snapshot ``{size, mtime_ns}``."""

    size: int
    mtime_ns: int

    @classmethod
    def of(cls, path: str | os.PathLike[str]) -> Stamp | None:
        """Return ``Stamp`` for ``path``, or ``None`` if missing/inaccessible."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        return cls(size=st.st_size, mtime_ns=st.st_mtime_ns)

    def to_dict(self) -> dict[str, int]:
        return {"size": self.size, "mtime_ns": self.mtime_ns}


StampLike = Union[Stamp, dict[str, Any], None]


def coerce_stamp(expected: StampLike) -> Stamp | None:
    """Normalize a ``Stamp`` or ``{"size": int, "mtime_ns": int}`` mapping."""
    if expected is None:
        return None
    if isinstance(expected, Stamp):
        return expected
    if isinstance(expected, dict) and "size" in expected and "mtime_ns" in expected:
        return Stamp(size=int(expected["size"]), mtime_ns=int(expected["mtime_ns"]))
    raise TypeError(f"Expected Stamp, dict{{size, mtime_ns}}, or None; got {type(expected).__name__}")


def _get_file_safety_guards() -> tuple[Callable[[str], str | None], Callable[..., str | None]]:
    """Resolve ``agent.file_safety`` guards, failing closed if unavailable."""
    mod = sys.modules.get("agent.file_safety")
    if mod is None:
        try:
            from agent.file_safety import get_read_block_error, get_write_denied_error
        except ImportError as exc:
            raise SafetyError(f"agent.file_safety is unavailable: {exc}") from exc
        read_guard = get_read_block_error
        write_guard = get_write_denied_error
    else:
        read_guard = getattr(mod, "get_read_block_error", None)
        write_guard = getattr(mod, "get_write_denied_error", None)
    if not callable(read_guard) or not callable(write_guard):
        raise SafetyError("agent.file_safety is missing required guard functions")
    return (
        cast(Callable[[str], "str | None"], read_guard),
        cast(Callable[..., "str | None"], write_guard),
    )


def _check_extension(path_str: str, label: str) -> None:
    suffix = Path(path_str).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise SafetyError(
            f"Unsupported extension for {label} ({suffix or '<none>'}); "
            "only .md and .markdown files are allowed."
        )


def resolve_guarded_path(path: str | os.PathLike[str], *, write: bool = False) -> Path:
    """Validate extension and ``agent.file_safety`` guards, returning canonical ``Path``.

    Runs ``agent.file_safety`` checks on the raw input (for NT-namespace safety),
    the absolute expanded path, and the resolved canonical path so symlinks
    cannot bypass extension or credential/protected-path guards.
    """
    raw = os.fspath(path)
    read_guard, write_guard = _get_file_safety_guards()

    # Check raw string first so NT-namespace paths are rejected before resolution.
    err = read_guard(raw)
    if err:
        raise SafetyError(err)
    if write:
        err = write_guard(raw, verb="Write")
        if err:
            raise SafetyError(err)

    expanded = os.path.expanduser(raw)
    abs_path = os.path.abspath(expanded)
    _check_extension(abs_path, abs_path)

    err = read_guard(abs_path)
    if err:
        raise SafetyError(err)
    if write:
        err = write_guard(abs_path, verb="Write")
        if err:
            raise SafetyError(err)

    real_path = os.path.realpath(abs_path)
    if real_path != abs_path:
        _check_extension(real_path, real_path)
        err = read_guard(real_path)
        if err:
            raise SafetyError(err)
        if write:
            err = write_guard(real_path, verb="Write")
            if err:
                raise SafetyError(err)

    return Path(real_path)


_DOC_LOCKS_GUARD = threading.Lock()
_DOC_LOCKS: dict[tuple[int, int, str] | str, threading.RLock] = {}


def _doc_lock_key(canonical: Path) -> tuple[int, int, str] | str:
    try:
        parent_st = os.stat(canonical.parent)
        norm_name = unicodedata.normalize(
            "NFD",
            unicodedata.normalize("NFD", os.path.normcase(canonical.name)).casefold(),
        )
        return (parent_st.st_dev, parent_st.st_ino, norm_name)
    except OSError:
        return unicodedata.normalize(
            "NFD",
            unicodedata.normalize("NFD", os.path.normcase(os.fspath(canonical))).casefold(),
        )


def document_lock(canonical: str | os.PathLike[str]) -> threading.RLock:
    """Return the per-document reentrant lock keyed by parent inode + casefolded name."""
    canon_path = Path(os.path.realpath(os.fspath(canonical)))
    key = _doc_lock_key(canon_path)
    with _DOC_LOCKS_GUARD:
        lock = _DOC_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DOC_LOCKS[key] = lock
        return lock


def verify_stamp(canonical: Path, expected: Stamp | None) -> Stamp | None:
    """Verify ``canonical`` matches ``expected``.

    If ``expected`` is provided and the file has vanished or its ``{size, mtime_ns}``
    differs, raises :class:`FileChangedError`.
    """
    now = Stamp.of(canonical)
    if expected is not None:
        if now is None or now != expected:
            raise FileChangedError("fileChanged: target file changed or vanished since it was read.")
    return now


def read_guarded_text(
    path: str | os.PathLike[str],
    *,
    expected: StampLike = None,
) -> tuple[Path, str, bool, Stamp]:
    """Read UTF-8 text from ``path`` after safety and optional stamp checks.

    Returns ``(canonical_path, text_without_bom, has_bom, stamp)``.
    """
    canonical = resolve_guarded_path(path, write=False)
    expected_stamp = coerce_stamp(expected)
    verify_stamp(canonical, expected_stamp)

    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    fd = -1
    try:
        fd = os.open(canonical, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnreadableError(f"Unable to read '{canonical}': target is not a regular file.")
        if st.st_nlink != 1:
            raise SafetyError(
                f"Refusing to read '{canonical}': hardlinked file (st_nlink={st.st_nlink}) is not allowed."
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read()
    except (UnreadableError, SafetyError):
        raise
    except OSError as exc:
        if expected_stamp is not None and not canonical.exists():
            raise FileChangedError("fileChanged: target file vanished.") from exc
        raise UnreadableError(f"Unable to read '{canonical}': {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    stamp = Stamp(size=st.st_size, mtime_ns=st.st_mtime_ns)
    if expected_stamp is not None and stamp != expected_stamp:
        raise FileChangedError("fileChanged: target file changed while reading.")

    has_bom = data.startswith(UTF8_BOM)
    payload = data[len(UTF8_BOM) :] if has_bom else data
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UnreadableError(f"File '{canonical}' is not valid UTF-8: {exc}") from exc

    return canonical, text, has_bom, stamp


def write_guarded_atomic(
    canonical: Path,
    text: str,
    *,
    has_bom: bool = False,
    expected: Stamp | None = None,
) -> Stamp:
    """Atomically write ``text`` to ``canonical`` via a sibling tempfile + ``os.replace``.

    - Preserves original file permissions when ``canonical`` already exists, or
      applies ``0o666 & ~umask`` when creating a new file.
    - Prepends UTF-8 BOM if ``has_bom`` is True.
    - Rechecks ``expected`` stamp immediately before ``os.replace`` (still subject
      to the unavoidable OS TOCTOU window between ``stat`` and ``os.replace``).
    - Cleans up the temporary file on any error (including ``KeyboardInterrupt``)
      without masking the primary exception.
    """
    # Re-verify canonical path on write in case a caller passed a Path directly.
    canonical = resolve_guarded_path(canonical, write=True)

    pre_stat: os.stat_result | None
    try:
        pre_stat = os.stat(canonical)
    except OSError:
        pre_stat = None

    if expected is not None:
        if pre_stat is None or Stamp(size=pre_stat.st_size, mtime_ns=pre_stat.st_mtime_ns) != expected:
            raise FileChangedError("fileChanged: target file changed or vanished before write.")

    if has_bom:
        encoded = UTF8_BOM + text.encode("utf-8")
    else:
        encoded = text.encode("utf-8")

    tmp_path: str | None = None
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd: int | None = None
        for _ in range(32):
            candidate = str(canonical.parent / f".{canonical.name}.imark-{secrets.token_hex(8)}.tmp")
            try:
                fd = os.open(candidate, flags, 0o666)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"Unable to create unique temporary file in '{canonical.parent}'")
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)

        if pre_stat is not None:
            os.chmod(tmp_path, stat.S_IMODE(pre_stat.st_mode))

        # Optimistic recheck immediately before os.replace (not a cross-process lock).
        recheck_stamp = expected
        if recheck_stamp is None and pre_stat is not None:
            recheck_stamp = Stamp(size=pre_stat.st_size, mtime_ns=pre_stat.st_mtime_ns)
        if recheck_stamp is not None:
            now = Stamp.of(canonical)
            if now is None or now != recheck_stamp:
                raise FileChangedError("fileChanged: target file changed before atomic replace.")
        elif os.path.lexists(canonical):
            raise FileChangedError("fileChanged: target file appeared before atomic replace.")

        os.replace(tmp_path, canonical)
        tmp_path = None  # Replaced; no longer exists at temp path.
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    new_stamp = Stamp.of(canonical)
    if new_stamp is None:
        raise UnreadableError(f"Written file '{canonical}' could not be stat'd.")
    return new_stamp
