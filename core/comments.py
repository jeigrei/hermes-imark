"""Pure-Python parser and formatter for Imark in-file HTML comment annotations.

Mirrors upstream migsilva89/imark (v0.8.0, commit 09342d5b2ef9f7dee95771f9ebec5e4fbd2a1089):
- agent/imark.mjs (parseNotes, formatNotes, flatten)
- Sources/Imark/Comments.swift (format, attribute/body escaping, fences)
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import math
import os
import re
import time
from typing import Any
import unicodedata

from .safety import (
    FileChangedError,
    ImarkError,
    SafetyError,
    Stamp,
    StampLike,
    UnreadableError,
    coerce_stamp,
    read_guarded_text,
    resolve_guarded_path,
    verify_stamp,
    write_guarded_atomic,
    document_lock,
)

# ECMAScript WhiteSpace + LineTerminator (matches JS RegExp `\s` exactly).
_JS_WS = (
    r"[\t\n\v\f\r \u00a0\u1680\u2000-\u200a"
    r"\u2028\u2029\u202f\u205f\u3000\ufeff]"
)
_JS_TRIM_CHARS = (
    "\t\n\v\f\r \u00a0\u1680"
    + "".join(chr(cp) for cp in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)

OPEN_LINE = re.compile(rf"^{_JS_WS}*<!--{_JS_WS}*imark(?![A-Za-z0-9_])")
CLOSE_LINE = re.compile(rf"^{_JS_WS}*-->{_JS_WS}*$")
FENCE_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n\r\u2028\u2029]*)$")
ATTR_PATTERN = re.compile(r'(\w+)="([^"]*)"', re.ASCII)
HEADING_LINE = re.compile(rf"^#{{1,6}}{_JS_WS}")

NONSTANDARD_COLORS = frozenset({"amber", "green", "blue", "red"})

_CODE_SPAN_RE = re.compile(r"(`+)([^`]*?)\1")
_LINK_IMG_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_STRIKE_RE = re.compile(r"~~([\s\S]+?)~~")
_BOLD_STAR_RE = re.compile(rf"\*\*(?!{_JS_WS})([\s\S]+?)(?<!{_JS_WS})\*\*")
_ITALIC_STAR_RE = re.compile(rf"\*(?!{_JS_WS})([\s\S]+?)(?<!{_JS_WS})\*")
_BOLD_UNDER_RE = re.compile(
    rf"(?<![A-Za-z0-9_])__(?!{_JS_WS})([\s\S]+?)(?<!{_JS_WS})__(?![A-Za-z0-9_])"
)
_ITALIC_UNDER_RE = re.compile(
    rf"(?<![A-Za-z0-9_])_(?!{_JS_WS})([\s\S]+?)(?<!{_JS_WS})_(?![A-Za-z0-9_])"
)
_PARKED_CODE_RE = re.compile(r"\x00(\d+)\x00")
_WS_RE = re.compile(rf"{_JS_WS}+")
_ATTR_END_RE = re.compile(rf"-->{_JS_WS}*$")
_HEADING_PREFIX_RE = re.compile(rf"^#+{_JS_WS}*")

_JS_HEX_RE = re.compile(r"^0[xX][0-9a-fA-F]+$", re.ASCII)
_JS_OCT_RE = re.compile(r"^0[oO][0-7]+$", re.ASCII)
_JS_BIN_RE = re.compile(r"^0[bB][01]+$", re.ASCII)
_JS_DEC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$", re.ASCII)

_ES_DATE_RE = re.compile(
    r"^(?P<year>[+-]\d{6}|\d{4})"
    r"(?:-(?P<month>\d{2})(?:-(?P<day>\d{2}))?)?"
    r"(?:"
    r"(?P<date_tz>[Zz])"
    r"|"
    r"[Tt ](?P<hour>\d{2}):(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2})(?:\.(?P<fraction>\d+))?)?"
    r"(?P<tz>[Zz]|[+-]\d{2}:?\d{2})?"
    r")?$",
    re.ASCII,
)

_MAX_EPOCH_MS = 8_640_000_000_000_000
_MS_PER_DAY = 86_400_000


def _js_trim(text: str) -> str:
    return text.strip(_JS_TRIM_CHARS)


def _is_swift_ws(ch: str) -> bool:
    return ch in "\t\n\v\f\r\u0085" or unicodedata.category(ch) in ("Zs", "Zl", "Zp")


def _swift_trim(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and _is_swift_ws(text[start]):
        start += 1
    while end > start and _is_swift_ws(text[end - 1]):
        end -= 1
    return text[start:end]


def _closes_fence(line: str, opening: str) -> bool:
    fence = FENCE_LINE.match(line)
    return (
        fence is not None
        and fence.group(1)[0] == opening[0]
        and len(fence.group(1)) >= len(opening)
        and _js_trim(fence.group(2)) == ""
    )


def _fenced_lines(lines: list[str]) -> set[int]:
    """Return 0-based line indices belonging to every closed code fence."""
    fenced: set[int] = set()
    i = 0
    while i < len(lines):
        open_match = FENCE_LINE.match(lines[i])
        if not open_match:
            i += 1
            continue

        end = i + 1
        while end < len(lines) and not _closes_fence(lines[end], open_match.group(1)):
            end += 1
        if end >= len(lines):
            i += 1
            continue

        fenced.update(range(i, end + 1))
        i = end + 1
    return fenced


def _escape_attribute(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("\n", " ")


def _unescape_attribute(value: str) -> str:
    return value.replace("&quot;", '"').replace("&amp;", "&")


def _neutralize_body(body: str) -> str:
    return _swift_trim(body.replace("&", "&amp;").replace("-->", "--&gt;"))


def _unescape_body(value: str) -> str:
    return value.replace("--&gt;", "-->").replace("&amp;", "&")


def _attributes(line: str) -> dict[str, str]:
    out: dict[str, str] = {}
    start = line.index("imark") + len("imark")
    source = _ATTR_END_RE.sub("", line[start:])
    for match in ATTR_PATTERN.finditer(source):
        out[match.group(1)] = _unescape_attribute(match.group(2))
    return out


def flatten(text: str) -> str:
    """Flatten Markdown inline markup to match rendered text for orphan detection."""
    code: list[str] = []

    def _park(match: re.Match[str]) -> str:
        idx = len(code)
        code.append(match.group(2))
        return f"\x00{idx}\x00"

    result = _CODE_SPAN_RE.sub(_park, text)
    result = _LINK_IMG_RE.sub(r"\1", result)
    result = _STRIKE_RE.sub(r"\1", result)
    result = _BOLD_STAR_RE.sub(r"\1", result)
    result = _ITALIC_STAR_RE.sub(r"\1", result)
    result = _BOLD_UNDER_RE.sub(r"\1", result)
    result = _ITALIC_UNDER_RE.sub(r"\1", result)
    def _restore(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        return code[idx] if idx < len(code) else "undefined"

    result = _PARKED_CODE_RE.sub(_restore, result)
    result = _WS_RE.sub(" ", result)
    return _js_trim(result)


def _parse_js_number(raw: str) -> int | float | None:
    """Parse ``raw`` using JavaScript ``Number()`` rules; non-finite maps to ``None``."""
    s = _js_trim(raw)
    if s == "":
        return 0
    if s in ("Infinity", "+Infinity", "-Infinity"):
        return None
    if _JS_HEX_RE.match(s):
        return int(s, 16)
    if _JS_OCT_RE.match(s):
        return int(s, 8)
    if _JS_BIN_RE.match(s):
        return int(s, 2)
    if _JS_DEC_RE.match(s):
        val = float(s)
        if not math.isfinite(val):
            return None
        return int(val) if val.is_integer() else val
    return None


def parse_notes(source: str) -> list[dict[str, Any]]:
    """Parse all ``<!-- imark ... -->`` annotations in ``source`` in document order.

    ``nth`` mirrors JavaScript ``Number(attrs.nth)`` when ``attrs.nth`` is
    non-empty (defaulting to ``1`` when absent/empty), returning ``None`` for
    non-finite results (``NaN``, ``±Infinity``, or float overflow like
    ``1e400``), matching ``imark.mjs notes --json`` (``JSON.stringify`` emits
    ``null`` for all non-finite numbers).
    """
    lines = source.split("\n")
    notes: list[dict[str, Any]] = []
    inside: set[int] = set()
    fenced = _fenced_lines(lines)

    i = 0
    while i < len(lines):
        if not OPEN_LINE.search(lines[i]) or i in fenced:
            i += 1
            continue

        attrs = _attributes(lines[i])
        body_lines: list[str] = []
        end = i
        for j in range(i + 1, len(lines)):
            if CLOSE_LINE.search(lines[j]):
                end = j
                break
            body_lines.append(lines[j])
            end = j
        inside.update(range(i, end + 1))

        raw_nth = attrs.get("nth", "")
        nth: int | float | None = _parse_js_number(raw_nth) if raw_nth else 1

        notes.append(
            {
                "quote": attrs.get("quote", ""),
                "scope": "file" if attrs.get("scope") == "file" else "block",
                "by": attrs.get("by", ""),
                "at": attrs.get("at", ""),
                "nth": nth,
                "color": attrs.get("color", ""),
                "resolved": attrs.get("resolved", ""),
                "body": _js_trim(_unescape_body("\n".join(body_lines))),
                "line": i + 1,
                "heading": "",
                "anchor": "",
                "orphan": False,
            }
        )
        i = end + 1

    prose = ["" if idx in inside else line for idx, line in enumerate(lines)]
    flat = flatten("\n".join(prose))

    for note in notes:
        at = note["line"] - 1
        for j in range(at - 1, -1, -1):
            trimmed_prose = _js_trim(prose[j])
            if not note["anchor"] and trimmed_prose:
                note["anchor"] = trimmed_prose
            if HEADING_LINE.search(prose[j]):
                note["heading"] = _js_trim(_HEADING_PREFIX_RE.sub("", prose[j]))
                break
        note["orphan"] = (
            note["scope"] != "file"
            and note["quote"] != ""
            and flatten(note["quote"]) not in flat
        )

    return notes


def _days_from_civil(y: int, m: int, d: int) -> int:
    """Days since 1970-01-01 for proleptic Gregorian ``(y, m, d)`` with ``1 <= m <= 12``."""
    y -= m <= 2
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (m + (9 if m <= 2 else -3)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(z: int) -> tuple[int, int, int]:
    """Return ``(year, month, day)`` for days since 1970-01-01."""
    z += 719468
    era = z // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += m <= 2
    return y, m, d


def _parse_tz_offset_ms(tz_str: str) -> int | None:
    if tz_str in ("Z", "z"):
        return 0
    sign = 1 if tz_str[0] == "+" else -1
    digits = tz_str[1:].replace(":", "")
    th = int(digits[:2])
    tm = int(digits[2:])
    if not (0 <= th <= 23 and 0 <= tm <= 59):
        return None
    return sign * (th * 3600 + tm * 60) * 1000


def _local_offset_ms(naive_s: int) -> int:
    """Resolve local UTC offset in ms via ``time.localtime``; fall back to UTC on failure."""
    try:
        lt = time.localtime(naive_s)
        lt2 = time.localtime(naive_s - lt.tm_gmtoff)
        return lt2.tm_gmtoff * 1000
    except (OverflowError, OSError, ValueError):
        return 0


def _when(iso: str) -> str:
    """Format an ES date-time string as ``Date.prototype.toISOString().slice(0, 10)``.

    Uses epoch-millisecond proleptic Gregorian arithmetic to support years
    ``0000`` and ``±YYYYYY`` (within ``±8.64e15`` ms) and day 29–31 rollover
    without raising. Offset-less date-times use ``time.localtime`` (falling back
    to UTC if the platform ``localtime`` rejects the timestamp).
    """
    if not iso:
        return ""
    m = _ES_DATE_RE.match(iso)
    if m is None:
        return iso

    year_str = m.group("year")
    if year_str == "-000000":
        return iso
    year = int(year_str)

    month = int(m.group("month")) if m.group("month") is not None else 1
    day = int(m.group("day")) if m.group("day") is not None else 1
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return iso

    groups = m.groupdict()
    if groups.get("hour") is not None:
        hour = int(m.group("hour"))
        minute = int(m.group("minute"))
        second = int(m.group("second")) if m.group("second") is not None else 0
        frac = m.group("fraction") or ""
        ms = int((frac + "000")[:3])
        if hour == 24:
            if minute != 0 or second != 0 or ms != 0:
                return iso
        elif not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return iso

        days = _days_from_civil(year, month, day)
        naive_ms = ((days * 86400 + hour * 3600 + minute * 60 + second) * 1000) + ms

        tz_str = m.group("tz")
        if tz_str is None:
            offset_ms = _local_offset_ms(naive_ms // 1000)
        else:
            parsed_offset = _parse_tz_offset_ms(tz_str)
            if parsed_offset is None:
                return iso
            offset_ms = parsed_offset
        epoch_ms = naive_ms - offset_ms
    else:
        days = _days_from_civil(year, month, day)
        epoch_ms = days * _MS_PER_DAY

    if abs(epoch_ms) > _MAX_EPOCH_MS:
        return iso

    utc_days = epoch_ms // _MS_PER_DAY
    out_year, out_month, out_day = _civil_from_days(utc_days)
    if 0 <= out_year <= 9999:
        year_fmt = f"{out_year:04d}"
    elif out_year > 9999:
        year_fmt = f"+{out_year:06d}"
    else:
        year_fmt = f"-{-out_year:06d}"
    return f"{year_fmt}-{out_month:02d}-{out_day:02d}"[:10]


def format_notes(notes: list[dict[str, Any]]) -> str:
    """Format parsed notes into agent-readable Markdown."""
    if not notes:
        return "_No notes._"

    blocks: list[str] = []
    for i, note in enumerate(notes):
        who = ", ".join(p for p in [note.get("by") or "anonymous", _when(note.get("at", ""))] if p)
        if note.get("scope") == "file":
            head = "on the whole document"
        elif note.get("quote"):
            head = f"on \u201c{note['quote']}\u201d"
        else:
            head = "on the block above"

        lines = [f"### Note {i + 1} \u2014 {head}", f"{who} \u00b7 line {note['line']}"]
        if note.get("resolved"):
            lines.append(f"\u2713 Resolved {_when(note['resolved'])}")
        if note.get("heading"):
            lines.append(f"Section: {note['heading']}")
        if note.get("orphan"):
            lines.append("\u26a0\ufe0f Orphan \u2014 the quoted text is no longer in the document.")
        if note.get("anchor") and not note.get("orphan") and note.get("scope") != "file":
            lines.append(f"> {note['anchor']}")
        lines.extend(["", note.get("body") or "_(empty)_"])
        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def format_note(
    *,
    quote: str = "",
    body: str = "",
    color: str = "standard",
    author: str = "",
    date: datetime | str | None = None,
    occurrence: int = 1,
    scope: str = "block",
    resolved: str = "",
) -> str:
    """Format a single ``<!-- imark ... -->`` comment block.

    Note: ``datetime`` values are formatted to whole-second UTC (truncating
    sub-seconds, whereas Swift's ``ISO8601DateFormatter`` rounds).
    """
    if date is None:
        at_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif isinstance(date, datetime):
        dt = date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)
        at_str = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        at_str = _escape_attribute(str(date))

    attributes: list[str] = []
    if scope == "file":
        attributes.append('scope="file"')
    if quote:
        attributes.append(f'quote="{_escape_attribute(quote)}"')
    if author:
        attributes.append(f'by="{_escape_attribute(author)}"')
    attributes.append(f'at="{at_str}"')
    if occurrence > 1:
        attributes.append(f'nth="{occurrence}"')
    if color in NONSTANDARD_COLORS:
        attributes.append(f'color="{color}"')
    if resolved:
        attributes.append(f'resolved="{_escape_attribute(resolved)}"')

    return f"<!-- imark {' '.join(attributes)}\n{_neutralize_body(body)}\n-->"


# ---------------------------------------------------------------------------
# Guarded atomic document mutations (0-based line indexes matching Comments.swift)
# ---------------------------------------------------------------------------

TASK_BOX_RE = re.compile(
    r"^(?:[ \t]*>)*[ \t]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?\[([ xX])\] "
)
_COLOR_ATTR_RE = re.compile(r'\s*color="[^"]*"')
_RESOLVED_ATTR_RE = re.compile(r'(?<=\s)resolved="[^"]*"')
_TRAILING_CLOSE_RE = re.compile(r"\s*-->\s*$")

_UNDO_MAX_DEPTH = 10
_UNDO_STACKS: dict[str, deque[tuple[str, bool, Stamp]]] = {}


class NotATaskError(ImarkError):
    """Raised when ``set_task`` targets a non-task line, fenced line, or matching state."""


class UndoEmptyError(ImarkError):
    """Raised when ``undo`` is called with no recorded snapshots for the file."""


def _push_undo(canonical: os.PathLike[str] | str, text: str, has_bom: bool, post_stamp: Stamp) -> None:
    key = os.fspath(canonical)
    stack = _UNDO_STACKS.get(key)
    if stack is None:
        stack = deque(maxlen=_UNDO_MAX_DEPTH)
        _UNDO_STACKS[key] = stack
    stack.append((text, has_bom, post_stamp))


def _is_swift_horizontal_ws(ch: str) -> bool:
    """Match Swift ``CharacterSet.whitespaces``: ``\\t`` or Unicode category ``Zs``."""
    return ch == "\t" or unicodedata.category(ch) == "Zs"


def _swift_trim_ws(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and _is_swift_horizontal_ws(text[start]):
        start += 1
    while end > start and _is_swift_horizontal_ws(text[end - 1]):
        end -= 1
    return text[start:end]


def _strip_trailing_cr(line: str) -> str:
    # Deliberate CRLF deviation from Swift: strip a single trailing '\r' before
    # .whitespaces trimming so CRLF blank lines and CRLF '---' frontmatter
    # delimiters are recognized (Swift misplaces file notes above '---\r').
    return line[:-1] if line.endswith("\r") else line


def _is_blank(line: str) -> bool:
    return _swift_trim_ws(_strip_trailing_cr(line)) == ""


def _is_note_line(line: str) -> bool:
    return "<!--" in line and OPEN_LINE.search(line) is not None


def _count_notes(lines: list[str], above: int) -> int:
    fenced = _fenced_lines(lines)
    limit = min(max(above, 0), len(lines))
    return sum(1 for i in range(limit) if i not in fenced and _is_note_line(lines[i]))


def _top_of_body(lines: list[str]) -> int:
    """Return 0-based line index after closed ``---`` frontmatter, else ``0``."""
    if not lines or _swift_trim_ws(_strip_trailing_cr(lines[0])) != "---":
        return 0
    for idx in range(1, len(lines)):
        if _swift_trim_ws(_strip_trailing_cr(lines[idx])) == "---":
            return idx + 1
    return 0


def note_span(source: str, line: int) -> tuple[int, int]:
    """Convert a 1-based parser ``line`` into a 0-based inclusive ``(start, end)`` range.

    Deliberately differs from ``parse_notes``'s closing rule (which looks for a
    standalone ``-->`` line): mirrors the app/renderer ``notesIn`` rule by
    stopping at the first line ``j >= start`` containing ``-->`` (including the
    opening line itself for one-line ``<!-- imark ... -->`` notes). That narrower
    span ensures ``update_note``/``remove_note`` can never swallow neighbouring
    lines or subsequent notes. Raises ``ValueError`` if the note is unterminated.
    """
    lines = source.split("\n")
    start = line - 1
    if start < 0 or start >= len(lines):
        raise ValueError(f"1-based line {line} is out of range for document with {len(lines)} lines.")
    fenced = _fenced_lines(lines)
    if start in fenced or not OPEN_LINE.search(lines[start]):
        raise ValueError(f"1-based line {line} is not an unfenced imark note opening line.")
    for j in range(start, len(lines)):
        if "-->" in lines[j]:
            return start, j
    raise ValueError(f"1-based line {line} is an unterminated imark note (no '-->' found).")


def _clamp_note_range(start: int, end: int, lines: list[str]) -> tuple[int, int] | None:
    if not lines:
        return None
    lower = max(0, start)
    upper = min(len(lines) - 1, end)
    if lower > upper:
        return None
    first = lines[lower]
    if not (first.startswith("<!--") or "<!-- imark" in first):
        return None
    return lower, upper


def _recolour_line(line: str, color: str) -> str:
    # Deliberate deviation from Swift: strip a trailing '-->' on one-line notes
    # before recolouring so update_note emits a well-formed three-line note
    # instead of leaving the updated body visible with a stray '-->'.
    eol = "\r" if line.endswith("\r") else ""
    core = line[:-1] if eol else line
    core = _TRAILING_CLOSE_RE.sub("", core)
    out = _COLOR_ATTR_RE.sub("", core)
    if color in NONSTANDARD_COLORS:
        out += f' color="{color}"'
    return out + eol


def _stamp_resolved_line(line: str, resolved_value: str) -> str:
    # Deliberate deviation from Swift: on one-line notes, insert resolved="..."
    # before the trailing '-->' rather than appending after it as visible text.
    eol = "\r" if line.endswith("\r") else ""
    core = line[:-1] if eol else line
    close_match = _TRAILING_CLOSE_RE.search(core)
    if close_match is not None:
        head = core[: close_match.start()]
        tail = close_match.group(0)
    else:
        head = core
        tail = ""
    if _RESOLVED_ATTR_RE.search(head):
        updated_head = _RESOLVED_ATTR_RE.sub(lambda _m: f'resolved="{resolved_value}"', head, count=1)
    else:
        updated_head = f'{head} resolved="{resolved_value}"'
    return updated_head + tail + eol


def insert_note(
    path: str | os.PathLike[str],
    *,
    quote: str = "",
    body: str = "",
    color: str = "standard",
    after_line: int = 0,
    occurrence: int = 1,
    author: str = "",
    date: datetime | str | None = None,
    scope: str = "block",
    expected: StampLike = None,
) -> dict[str, Any]:
    """Insert an ``<!-- imark ... -->`` note at 0-based ``after_line`` (or ``topOfBody`` for ``scope='file'``)."""
    canonical = resolve_guarded_path(path, write=True)
    with document_lock(canonical):
        _, text, has_bom, stamp = read_guarded_text(canonical, expected=expected)

        lines = text.split("\n")
        at = _top_of_body(lines) if scope == "file" else min(max(after_line, 0), len(lines))

        formatted = format_note(
            quote=quote,
            body=body,
            color=color,
            author=author,
            date=date,
            occurrence=occurrence,
            scope=scope,
        )
        block = [formatted]
        if at > 0 and not _is_blank(lines[at - 1]):
            block.insert(0, "")
        if at < len(lines) and not _is_blank(lines[at]):
            block.append("")

        index = _count_notes(lines, at)
        lines[at:at] = block
        new_text = "\n".join(lines)

        new_stamp = write_guarded_atomic(canonical, new_text, has_bom=has_bom, expected=stamp)
        _push_undo(canonical, text, has_bom, new_stamp)
        return {"stamp": new_stamp, "index": index}


def update_note(
    path: str | os.PathLike[str],
    *,
    start: int,
    end: int,
    body: str,
    color: str = "standard",
    expected: StampLike = None,
) -> dict[str, Any]:
    """Update a note's body and ``color=`` over 0-based inclusive range ``start..end``."""
    canonical = resolve_guarded_path(path, write=True)
    with document_lock(canonical):
        _, text, has_bom, stamp = read_guarded_text(canonical, expected=expected)

        lines = text.split("\n")
        bounds = _clamp_note_range(start, end, lines)
        if bounds is None:
            return {"stamp": stamp, "updated": False}

        lower, upper = bounds
        lines[lower : upper + 1] = [
            _recolour_line(lines[lower], color),
            _neutralize_body(body),
            "-->",
        ]
        new_text = "\n".join(lines)

        new_stamp = write_guarded_atomic(canonical, new_text, has_bom=has_bom, expected=stamp)
        _push_undo(canonical, text, has_bom, new_stamp)
        return {"stamp": new_stamp, "updated": True}


def remove_note(
    path: str | os.PathLike[str],
    *,
    start: int,
    end: int,
    expected: StampLike = None,
) -> dict[str, Any]:
    """Remove a note over 0-based inclusive range ``start..end`` plus one adjacent blank line."""
    canonical = resolve_guarded_path(path, write=True)
    with document_lock(canonical):
        _, text, has_bom, stamp = read_guarded_text(canonical, expected=expected)

        lines = text.split("\n")
        bounds = _clamp_note_range(start, end, lines)
        if bounds is None:
            return {"stamp": stamp, "removed": False}

        cut_start, cut_end = bounds
        if cut_end + 1 < len(lines) and _is_blank(lines[cut_end + 1]):
            cut_end += 1
        elif cut_start > 0 and _is_blank(lines[cut_start - 1]):
            cut_start -= 1
        del lines[cut_start : cut_end + 1]
        new_text = "\n".join(lines)

        new_stamp = write_guarded_atomic(canonical, new_text, has_bom=has_bom, expected=stamp)
        _push_undo(canonical, text, has_bom, new_stamp)
        return {"stamp": new_stamp, "removed": True}


def resolve_notes(
    path: str | os.PathLike[str],
    *,
    lines: list[int] | set[int] | tuple[int, ...] | None = None,
    quotes: list[str] | set[str] | tuple[str, ...] | None = None,
    date: datetime | str | None = None,
    expected: StampLike = None,
) -> dict[str, Any]:
    """Stamp ``resolved="<YYYY-MM-DD>"`` on matching opening ``<!-- imark`` lines (0-based ``lines``)."""
    canonical = resolve_guarded_path(path, write=True)
    with document_lock(canonical):
        _, text, has_bom, stamp = read_guarded_text(canonical, expected=expected)

        if date is None:
            resolved_val = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        elif isinstance(date, datetime):
            dt = date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)
            resolved_val = dt.strftime("%Y-%m-%d")
        else:
            resolved_val = _escape_attribute(str(date))

        doc_lines = text.split("\n")
        fenced = _fenced_lines(doc_lines)
        target_lines = set(lines) if lines is not None else set()
        target_quotes = set(quotes) if quotes is not None else set()

        resolved_indices: list[int] = []
        for idx, line in enumerate(doc_lines):
            if idx in fenced or not OPEN_LINE.search(line):
                continue
            attrs = _attributes(line)
            line_match = idx in target_lines
            quote_match = bool(target_quotes) and ("quote" in attrs) and (attrs["quote"] in target_quotes)
            if not (line_match or quote_match):
                continue
            doc_lines[idx] = _stamp_resolved_line(line, resolved_val)
            resolved_indices.append(idx)

        if not resolved_indices:
            return {"stamp": stamp, "resolved_count": 0, "resolved_lines": []}

        new_text = "\n".join(doc_lines)
        new_stamp = write_guarded_atomic(canonical, new_text, has_bom=has_bom, expected=stamp)
        _push_undo(canonical, text, has_bom, new_stamp)
        return {
            "stamp": new_stamp,
            "resolved_count": len(resolved_indices),
            "resolved_lines": resolved_indices,
        }


def set_task(
    path: str | os.PathLike[str],
    *,
    line: int,
    checked: bool,
    expected: StampLike = None,
) -> dict[str, Any]:
    """Toggle a Markdown task checkbox on 0-based ``line`` outside code fences."""
    canonical = resolve_guarded_path(path, write=True)
    with document_lock(canonical):
        _, text, has_bom, stamp = read_guarded_text(canonical, expected=expected)

        lines = text.split("\n")
        if line < 0 or line >= len(lines) or line in _fenced_lines(lines):
            raise NotATaskError(f"Line {line} is out of range or inside a code fence.")

        match = TASK_BOX_RE.match(lines[line])
        if match is None:
            raise NotATaskError(f"Line {line} is not a Markdown task item.")

        is_checked = match.group(1) != " "
        target_checked = bool(checked)
        if is_checked == target_checked:
            raise NotATaskError(f"Task at line {line} is already {'checked' if target_checked else 'unchecked'}.")

        start_col, end_col = match.span(1)
        lines[line] = lines[line][:start_col] + ("x" if target_checked else " ") + lines[line][end_col:]
        new_text = "\n".join(lines)

        new_stamp = write_guarded_atomic(canonical, new_text, has_bom=has_bom, expected=stamp)
        _push_undo(canonical, text, has_bom, new_stamp)
        return {"stamp": new_stamp, "line": line, "checked": target_checked}


def save_document(
    path: str | os.PathLike[str],
    *,
    text: str,
    expected: StampLike = None,
) -> dict[str, Any]:
    """Atomically save full document ``text`` with optional ``expected`` stamp check."""
    canonical = resolve_guarded_path(path, write=True)
    expected_stamp = coerce_stamp(expected)
    with document_lock(canonical):
        verify_stamp(canonical, expected_stamp)

        pre_text: str | None = None
        pre_has_bom = False
        if canonical.exists():
            _, pre_text, pre_has_bom, pre_stamp = read_guarded_text(canonical, expected=expected_stamp)
            if expected_stamp is None:
                expected_stamp = pre_stamp

        has_bom = False if text.startswith("\ufeff") else pre_has_bom
        new_stamp = write_guarded_atomic(canonical, text, has_bom=has_bom, expected=expected_stamp)
        if pre_text is not None:
            _push_undo(canonical, pre_text, pre_has_bom, new_stamp)
        return {"stamp": new_stamp}


def undo(
    path: str | os.PathLike[str],
    *,
    expected: StampLike = None,
) -> dict[str, Any]:
    """Restore the most recent snapshot for ``path`` (10-deep per canonical file, stamp-checked)."""
    canonical = resolve_guarded_path(path, write=True)
    expected_stamp = coerce_stamp(expected)
    with document_lock(canonical):
        stack = _UNDO_STACKS.get(str(canonical))
        if not stack:
            verify_stamp(canonical, expected_stamp)
            raise UndoEmptyError(f"No undo snapshots available for '{canonical}'.")

        prev_text, prev_has_bom, recorded_stamp = stack[-1]
        effective_expected = expected_stamp if expected_stamp is not None else recorded_stamp
        verify_stamp(canonical, effective_expected)
        new_stamp = write_guarded_atomic(
            canonical,
            prev_text,
            has_bom=prev_has_bom,
            expected=effective_expected,
        )
        stack.pop()
        if stack:
            # Restamp the new top entry to the post-restore stamp so subsequent
            # undo() calls with expected=None do not treat our own restore as an
            # external modification.
            below_text, below_has_bom, _ = stack[-1]
            stack[-1] = (below_text, below_has_bom, new_stamp)
        return {"stamp": new_stamp, "restored": True}
