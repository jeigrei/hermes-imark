"""Tests for core.safety and core.comments guarded atomic document mutations."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import types
import unicodedata
import unittest
from unittest.mock import patch

from core.comments import (
    _UNDO_STACKS,
    NotATaskError,
    UndoEmptyError,
    insert_note,
    note_span,
    parse_notes,
    remove_note,
    resolve_notes,
    save_document,
    set_task,
    undo,
    update_note,
)
from core.safety import (
    FileChangedError,
    SafetyError,
    Stamp,
    UnreadableError,
    read_guarded_text,
    write_guarded_atomic,
)


def _make_mock_file_safety(
    blocked_reads: set[str] | None = None,
    denied_writes: set[str] | None = None,
) -> tuple[types.ModuleType, list[str], list[str]]:
    """Build an isolated mock ``agent.file_safety`` module recording checked paths."""
    blocked_reads = set() if blocked_reads is None else blocked_reads
    denied_writes = set() if denied_writes is None else denied_writes
    read_calls: list[str] = []
    write_calls: list[str] = []

    mod = types.ModuleType("agent.file_safety")

    def get_read_block_error(path: str) -> str | None:
        read_calls.append(path)
        if path.startswith("\\\\?\\UNC\\") or path.startswith("\\??\\"):
            return f"Read denied: NT namespace {path}"
        if path in blocked_reads or os.path.basename(path) == ".env":
            return f"Access denied: {path} is protected"
        return None

    def get_write_denied_error(path: str, *, verb: str = "Write", entry: bool = False) -> str | None:
        write_calls.append(path)
        if path.startswith("\\\\?\\UNC\\") or path.startswith("\\??\\"):
            return f"{verb} denied: NT namespace {path}"
        if path in denied_writes or os.path.basename(path) == ".env":
            return f"{verb} denied: {path} is protected"
        return None

    mod.get_read_block_error = get_read_block_error  # type: ignore[attr-defined]
    mod.get_write_denied_error = get_write_denied_error  # type: ignore[attr-defined]
    return mod, read_calls, write_calls


class MutationTestBase(unittest.TestCase):
    def setUp(self) -> None:
        _UNDO_STACKS.clear()
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_ctx.name)
        self.hermes_home = self.tmp / "hermes_home"
        self.pending_dir = self.tmp / "pending"
        self.hermes_home.mkdir()
        self.pending_dir.mkdir()
        self.env_patcher = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.hermes_home),
                "IMARK_PENDING_DIR": str(self.pending_dir),
            },
        )
        self.env_patcher.start()

        self.blocked_reads: set[str] = set()
        self.denied_writes: set[str] = set()
        self.mock_fs, self.read_calls, self.write_calls = _make_mock_file_safety(
            self.blocked_reads, self.denied_writes
        )
        agent_pkg = types.ModuleType("agent")
        agent_pkg.file_safety = self.mock_fs  # type: ignore[attr-defined]
        self.mod_patcher = patch.dict(
            sys.modules,
            {"agent": agent_pkg, "agent.file_safety": self.mock_fs},
        )
        self.mod_patcher.start()

    def tearDown(self) -> None:
        self.mod_patcher.stop()
        self.env_patcher.stop()
        _UNDO_STACKS.clear()
        self.tmp_ctx.cleanup()

    def _write_bytes(self, name: str, data: bytes, mode: int = 0o644) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.chmod(p, mode)
        return p


class NoteMutationTests(MutationTestBase):
    def test_insert_update_remove_resolve_exact_bytes_and_unknown_attrs(self) -> None:
        doc = self._write_bytes("plan.md", b"# Plan\n\nFirst paragraph.\nSecond paragraph.\n")
        stamp0 = Stamp.of(doc)
        assert stamp0 is not None

        # Insert after line 2 (0-based "First paragraph.") -> pads blank lines around note.
        res1 = insert_note(
            doc,
            quote="First paragraph.",
            body="Check this.",
            color="amber",
            after_line=3,
            occurrence=1,
            author="reviewer",
            date="2026-11-26T10:00:00Z",
            scope="block",
            expected=stamp0,
        )
        self.assertEqual(res1["index"], 0)
        expected_after_insert = (
            b"# Plan\n\n"
            b"First paragraph.\n\n"
            b'<!-- imark quote="First paragraph." by="reviewer" at="2026-11-26T10:00:00Z" color="amber"\n'
            b"Check this.\n"
            b"-->\n\n"
            b"Second paragraph.\n"
        )
        self.assertEqual(doc.read_bytes(), expected_after_insert)

        # Inject unknown attributes on the opening line and update body + color.
        with_unknown = expected_after_insert.decode("utf-8").replace(
            'color="amber"',
            'custom="keep-me"  color="amber" extra="v2"',
        )
        doc.write_text(with_unknown, encoding="utf-8")
        stamp_unknown = Stamp.of(doc)

        # Update note (0-based lines 4..6).
        res2 = update_note(
            doc,
            start=4,
            end=6,
            body="  Updated & --> body  ",
            color="blue",
            expected=stamp_unknown,
        )
        self.assertTrue(res2["updated"])
        expected_after_update = (
            "# Plan\n\n"
            "First paragraph.\n\n"
            '<!-- imark quote="First paragraph." by="reviewer" at="2026-11-26T10:00:00Z" '
            'custom="keep-me" extra="v2" color="blue"\n'
            "Updated &amp; --&gt; body\n"
            "-->\n\n"
            "Second paragraph.\n"
        ).encode("utf-8")
        self.assertEqual(doc.read_bytes(), expected_after_update)

        # Resolve note by 0-based line (parser line is 1-based: line 5 -> 0-based 4).
        parsed = parse_notes(doc.read_text(encoding="utf-8"))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["line"], 5)

        res3 = resolve_notes(
            doc,
            lines=[parsed[0]["line"] - 1],
            date="2026-11-26",
            expected=res2["stamp"],
        )
        self.assertEqual(res3["resolved_count"], 1)
        self.assertEqual(res3["resolved_lines"], [4])
        resolved_text = doc.read_text(encoding="utf-8")
        self.assertIn(
            '<!-- imark quote="First paragraph." by="reviewer" at="2026-11-26T10:00:00Z" '
            'custom="keep-me" extra="v2" color="blue" resolved="2026-11-26"',
            resolved_text,
        )
        # Re-resolving updates resolved= in place rather than duplicating.
        res3b = resolve_notes(
            doc,
            quotes=["First paragraph."],
            date=datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc),
            expected=res3["stamp"],
        )
        self.assertEqual(res3b["resolved_count"], 1)
        self.assertEqual(doc.read_text(encoding="utf-8").count("resolved="), 1)
        self.assertIn('resolved="2026-11-27"', doc.read_text(encoding="utf-8"))

        # Remove note (0-based 4..6) removes one adjacent blank line.
        res4 = remove_note(doc, start=4, end=6, expected=res3b["stamp"])
        self.assertTrue(res4["removed"])
        self.assertEqual(doc.read_bytes(), b"# Plan\n\nFirst paragraph.\n\nSecond paragraph.\n")

    def test_frontmatter_file_scope_and_unterminated_frontmatter(self) -> None:
        doc = self._write_bytes(
            "fm.md",
            b"---\ntitle: Spec\n---\n# Heading\n\nBody.\n",
        )
        res = insert_note(
            doc,
            body="Doc-level note",
            author="a",
            date="2026-11-26T00:00:00Z",
            scope="file",
        )
        self.assertEqual(res["index"], 0)
        self.assertEqual(
            doc.read_text(encoding="utf-8"),
            "---\ntitle: Spec\n---\n\n"
            '<!-- imark scope="file" by="a" at="2026-11-26T00:00:00Z"\n'
            "Doc-level note\n"
            "-->\n\n"
            "# Heading\n\nBody.\n",
        )

        # Unterminated frontmatter falls back to line 0.
        unclosed = self._write_bytes("unclosed.md", b"---\ntitle: Half\n# Heading\n")
        insert_note(
            unclosed,
            body="Top",
            date="2026-11-26T00:00:00Z",
            scope="file",
        )
        self.assertTrue(
            unclosed.read_text(encoding="utf-8").startswith(
                '<!-- imark scope="file" at="2026-11-26T00:00:00Z"\nTop\n-->\n\n---'
            )
        )

    def test_insert_after_list_and_table_enclosing_blocks(self) -> None:
        doc = self._write_bytes(
            "blocks.md",
            b"- item one\n- item two\n\n| A | B |\n|---|---|\n| 1 | 2 |\nAfter.\n",
        )
        # Insert after list (0-based line 2, which is already blank).
        r1 = insert_note(
            doc,
            quote="item one",
            body="List note",
            after_line=2,
            date="2026-11-26T00:00:00Z",
        )
        self.assertEqual(r1["index"], 0)
        # List remains contiguous, note sits after list.
        lines = doc.read_text(encoding="utf-8").split("\n")
        self.assertEqual(lines[0], "- item one")
        self.assertEqual(lines[1], "- item two")
        self.assertTrue(lines[3].startswith("<!-- imark"))

        # Insert after table (now at line 9, before "After.").
        table_end = lines.index("| 1 | 2 |") + 1
        r2 = insert_note(
            doc,
            quote="2",
            body="Table note",
            after_line=table_end,
            date="2026-11-26T00:00:00Z",
            expected=r1["stamp"],
        )
        self.assertEqual(r2["index"], 1)
        text = doc.read_text(encoding="utf-8")
        self.assertIn("| 1 | 2 |\n\n<!-- imark quote=\"2\"", text)

    def test_bom_and_crlf_and_unusual_whitespace_preserved(self) -> None:
        raw = (
            b"\xef\xbb\xbf---\r\ntitle: Win\r\n---\r\n\r\n"
            b"Paragraph one.\r\n\r\n"
            b"- [ ] Task one\r\n"
        )
        doc = self._write_bytes("win.markdown", raw)
        r1 = insert_note(
            doc,
            body="\u0085\u00a0\u2028\x1cNote\x1f\u3000",
            date="2026-11-26T00:00:00Z",
            scope="file",
        )
        data1 = doc.read_bytes()
        self.assertTrue(data1.startswith(b"\xef\xbb\xbf---\r\ntitle: Win\r\n---\r\n"))
        self.assertIn(b"\n\x1cNote\x1f\n-->", data1)
        self.assertIn(b"\r\nParagraph one.\r\n\r\n- [ ] Task one\r\n", data1)

        # Toggle task in CRLF+BOM file.
        lines = doc.read_text(encoding="utf-8").lstrip("\ufeff").split("\n")
        task_idx = next(i for i, l in enumerate(lines) if "[ ]" in l)
        r2 = set_task(doc, line=task_idx, checked=True, expected=r1["stamp"])
        data2 = doc.read_bytes()
        self.assertTrue(data2.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"- [x] Task one\r\n", data2)

        # save_document without BOM in text preserves existing file BOM.
        r3 = save_document(doc, text="Plain\r\n", expected=r2["stamp"])
        self.assertEqual(doc.read_bytes(), b"\xef\xbb\xbfPlain\r\n")

        # Undo restores BOM + CRLF bytes.
        undo(doc, expected=r3["stamp"])
        self.assertEqual(doc.read_bytes(), data2)

    def test_clamp_invalid_range_and_remove_adjacent_blank(self) -> None:
        doc = self._write_bytes("clamp.md", b"Para.\n\n<!-- imark\nBody\n-->\n")
        r_noop = update_note(doc, start=0, end=1, body="Nope")
        self.assertFalse(r_noop["updated"])
        with self.assertRaises(UndoEmptyError):
            undo(doc)

        # Note at end with preceding blank line removes adjacent blank line.
        r_rem = remove_note(doc, start=2, end=99)
        self.assertTrue(r_rem["removed"])
        self.assertEqual(doc.read_bytes(), b"Para.")

        # Exact range with following blank line removes following blank line.
        doc2 = self._write_bytes("clamp2.md", b"Para.\n\n<!-- imark\nBody\n-->\n\nAfter.\n")
        remove_note(doc2, start=2, end=4)
        self.assertEqual(doc2.read_bytes(), b"Para.\n\nAfter.\n")


class TaskToggleTests(MutationTestBase):
    def test_blockquote_list_uppercase_fence_and_same_state(self) -> None:
        doc = self._write_bytes(
            "tasks.md",
            "\n".join(
                [
                    "> - [ ] Quoted bullet",
                    "> > 12) [X] Nested numbered upper",
                    "\t[ ] Bare indented",
                    "```markdown",
                    "- [ ] Fenced task",
                    "```",
                    "- [ ]No space after bracket",
                ]
            ).encode("utf-8"),
        )
        r1 = set_task(doc, line=0, checked=True)
        r2 = set_task(doc, line=1, checked=False, expected=r1["stamp"])
        r3 = set_task(doc, line=2, checked=True, expected=r2["stamp"])
        lines = doc.read_text(encoding="utf-8").split("\n")
        self.assertEqual(lines[0], "> - [x] Quoted bullet")
        self.assertEqual(lines[1], "> > 12) [ ] Nested numbered upper")
        self.assertEqual(lines[2], "\t[x] Bare indented")

        # Fenced task rejected.
        with self.assertRaises(NotATaskError):
            set_task(doc, line=4, checked=True, expected=r3["stamp"])
        # Already-selected state rejected.
        with self.assertRaises(NotATaskError):
            set_task(doc, line=0, checked=True, expected=r3["stamp"])
        with self.assertRaises(NotATaskError):
            set_task(doc, line=1, checked=False, expected=r3["stamp"])
        # Missing space after bracket rejected.
        with self.assertRaises(NotATaskError):
            set_task(doc, line=6, checked=True, expected=r3["stamp"])
        # Out of range rejected.
        with self.assertRaises(NotATaskError):
            set_task(doc, line=99, checked=True, expected=r3["stamp"])


class SafetyAndConcurrencyTests(MutationTestBase):
    def test_denied_extension_and_protected_file_via_all_paths(self) -> None:
        bad_ext = self._write_bytes("notes.txt", b"- [ ] task\n")
        protected = self._write_bytes("secret.md", b"- [ ] task\n")
        self.blocked_reads.add(str(protected.resolve()))
        self.denied_writes.add(str(protected.resolve()))

        ops = [
            lambda p: read_guarded_text(p),
            lambda p: insert_note(p, body="x"),
            lambda p: update_note(p, start=0, end=0, body="x"),
            lambda p: remove_note(p, start=0, end=0),
            lambda p: resolve_notes(p, lines=[0]),
            lambda p: set_task(p, line=0, checked=True),
            lambda p: save_document(p, text="x"),
            lambda p: undo(p),
        ]
        for target in (bad_ext, protected):
            for op in ops:
                with self.subTest(target=target.name):
                    with self.assertRaises(SafetyError):
                        op(target)

        # NT-namespace path blocked before resolution.
        with self.assertRaises(SafetyError):
            read_guarded_text(r"\\?\UNC\attacker\share\doc.md")

    def test_symlink_protected_target_rejected_and_valid_symlink_preserved(self) -> None:
        protected = self._write_bytes("protected.md", b"secret\n")
        self.blocked_reads.add(str(protected.resolve()))
        bad_link = self.tmp / "innocent.md"
        bad_link.symlink_to(protected)
        with self.assertRaises(SafetyError):
            insert_note(bad_link, body="x")

        txt_target = self._write_bytes("real.txt", b"not md\n")
        txt_link = self.tmp / "masked.md"
        txt_link.symlink_to(txt_target)
        with self.assertRaises(SafetyError):
            read_guarded_text(txt_link)

        # Valid symlink to .md target mutates target and preserves symlink.
        valid_target = self._write_bytes("target.md", b"- [ ] item\n")
        valid_link = self.tmp / "link.md"
        valid_link.symlink_to(valid_target)
        r = set_task(valid_link, line=0, checked=True)
        self.assertTrue(valid_link.is_symlink())
        self.assertEqual(valid_target.read_text(encoding="utf-8"), "- [x] item\n")
        # Undo via symlink or target shares canonical undo stack.
        undo(valid_target, expected=r["stamp"])
        self.assertEqual(valid_target.read_text(encoding="utf-8"), "- [ ] item\n")

    def test_stale_and_deleted_file_rejected_with_file_changed(self) -> None:
        doc = self._write_bytes("stale.md", b"Hello\n- [ ] task\n")
        old_stamp = Stamp.of(doc)
        assert old_stamp is not None
        with self.assertRaises(AttributeError):
            old_stamp.size = 999  # type: ignore[misc]

        # External edit invalidates old_stamp.
        doc.write_bytes(b"Hello modified\n- [ ] task\n")
        for op in (
            lambda: insert_note(doc, body="x", expected=old_stamp),
            lambda: update_note(doc, start=0, end=0, body="x", expected=old_stamp),
            lambda: remove_note(doc, start=0, end=0, expected=old_stamp),
            lambda: resolve_notes(doc, lines=[0], expected=old_stamp),
            lambda: set_task(doc, line=1, checked=True, expected=old_stamp),
            lambda: save_document(doc, text="new", expected=old_stamp),
        ):
            with self.assertRaises(FileChangedError) as ctx:
                op()
            self.assertEqual(ctx.exception.code, "fileChanged")

        # Vanished file with expected stamp also raises fileChanged.
        doc.unlink()
        with self.assertRaises(FileChangedError):
            save_document(doc, text="recreate", expected=old_stamp)

    def test_atomic_failure_cleanup_and_mode_preservation(self) -> None:
        doc = self._write_bytes("mode.md", b"Initial\n", mode=0o640)
        stamp = Stamp.of(doc)

        with patch("core.safety.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_guarded_atomic(doc, "Corrupted\n", expected=stamp)

        # Original content untouched and no leftover .imark-*.tmp files.
        self.assertEqual(doc.read_bytes(), b"Initial\n")
        leftovers = [p for p in self.tmp.iterdir() if ".imark-" in p.name]
        self.assertEqual(leftovers, [])

        # Successful write preserves 0o640 permissions.
        r = insert_note(doc, body="ok", date="2026-11-26T00:00:00Z", expected=stamp)
        self.assertEqual(stat.S_IMODE(os.stat(doc).st_mode), 0o640)
        undo(doc, expected=r["stamp"])
        self.assertEqual(stat.S_IMODE(os.stat(doc).st_mode), 0o640)

    def test_undo_10_limit_no_snapshot_on_failure_and_stale_undo(self) -> None:
        doc = self._write_bytes("history.md", b"v0\n")
        st = Stamp.of(doc)

        # 11 successful edits.
        for i in range(1, 12):
            res = save_document(doc, text=f"v{i}\n", expected=st)
            st = res["stamp"]

        # Failed mutation must NOT push a snapshot.
        with self.assertRaises(NotATaskError):
            set_task(doc, line=0, checked=True, expected=st)

        # External edit makes undo fail with FileChangedError without popping stack.
        doc.write_bytes(b"external\n")
        with self.assertRaises(FileChangedError):
            undo(doc, expected=st)

        # Now undo with current stamp succeeds and pops v10..v1 (10 snapshots).
        cur_stamp = Stamp.of(doc)
        for expected_ver in range(10, 0, -1):
            u = undo(doc, expected=cur_stamp)
            cur_stamp = u["stamp"]
            self.assertEqual(doc.read_text(encoding="utf-8"), f"v{expected_ver}\n")

        # 11th undo fails (10-deep limit).
        with self.assertRaises(UndoEmptyError):
            undo(doc, expected=cur_stamp)

    def test_write_only_denial_on_symlink_and_write_calls_include_abs_and_real(self) -> None:
        target = self._write_bytes("real_doc.md", b"- [ ] task\n<!-- imark quote=\"q\"\nbody\n-->\n")
        link = self.tmp / "link_doc.md"
        link.symlink_to(target)

        # Seed an undo snapshot on target so undo(link) reaches the write path when allowed.
        set_task(target, line=0, checked=True)
        set_task(target, line=0, checked=False)

        # Block ONLY writes on the symlink path (reads are allowed).
        self.denied_writes.add(str(link.resolve(strict=False)) if False else os.path.abspath(link))
        ops = [
            ("insert_note", lambda p: insert_note(p, body="x")),
            ("update_note", lambda p: update_note(p, start=1, end=3, body="x")),
            ("remove_note", lambda p: remove_note(p, start=1, end=3)),
            ("resolve_notes", lambda p: resolve_notes(p, lines=[1], date="2026-11-26")),
            ("set_task", lambda p: set_task(p, line=0, checked=True)),
            ("save_document", lambda p: save_document(p, text="new\n")),
            ("undo", lambda p: undo(p)),
        ]
        for name, op in ops:
            with self.subTest(op=name, phase="denied"):
                with self.assertRaises(SafetyError):
                    op(link)

        # Allow writes again and verify write_calls records BOTH abs(link) and real(target).
        self.denied_writes.clear()
        abs_link = os.path.abspath(link)
        real_target = os.path.realpath(target)
        for name, op in ops:
            with self.subTest(op=name, phase="allowed"):
                # Reset file to known state before each op.
                save_document(target, text='- [ ] task\n<!-- imark quote="q"\nbody\n-->\n')
                if name == "undo":
                    set_task(target, line=0, checked=True)
                self.write_calls.clear()
                op(link)
                self.assertIn(abs_link, self.write_calls)
                self.assertIn(real_target, self.write_calls)

    def test_undo_without_expected_rejects_external_edit_and_vanished_file(self) -> None:
        doc = self._write_bytes("undo_guard.md", b"- [ ] one\n")
        set_task(doc, line=0, checked=True)

        # External edit invalidates implicit undo (expected=None) without popping stack.
        doc.write_bytes(b"- [x] one\nExternal paragraph.\n")
        with self.assertRaises(FileChangedError):
            undo(doc)
        self.assertEqual(doc.read_bytes(), b"- [x] one\nExternal paragraph.\n")

        # Vanished file also raises FileChangedError without recreating it.
        doc.unlink()
        with self.assertRaises(FileChangedError):
            undo(doc)
        self.assertFalse(doc.exists())

        # Recreating file and passing explicit expected stamp still wins and pops.
        doc.write_bytes(b"- [x] one\nExternal paragraph.\n")
        cur = Stamp.of(doc)
        undo(doc, expected=cur)
        self.assertEqual(doc.read_bytes(), b"- [ ] one\n")

    def test_multi_step_implicit_undo_restamps_and_detects_outside_edit(self) -> None:
        # (a) N edits (N >= 3), then N implicit undo() calls restore original bytes,
        # and one more raises UndoEmptyError.
        original = b"- [ ] a\n- [ ] b\n- [ ] c\n"
        doc = self._write_bytes("multi_undo.md", original)
        set_task(doc, line=0, checked=True)
        set_task(doc, line=1, checked=True)
        set_task(doc, line=2, checked=True)

        undo(doc)
        self.assertEqual(doc.read_bytes(), b"- [x] a\n- [x] b\n- [ ] c\n")
        undo(doc)
        self.assertEqual(doc.read_bytes(), b"- [x] a\n- [ ] b\n- [ ] c\n")
        undo(doc)
        self.assertEqual(doc.read_bytes(), original)
        with self.assertRaises(UndoEmptyError):
            undo(doc)

        # (b) Explicit undo(expected=...) followed by implicit undo() succeeds.
        doc2 = self._write_bytes("explicit_then_implicit.md", b"- [ ] x\n- [ ] y\n")
        r1 = set_task(doc2, line=0, checked=True)
        r2 = set_task(doc2, line=1, checked=True, expected=r1["stamp"])
        undo(doc2, expected=r2["stamp"])
        self.assertEqual(doc2.read_bytes(), b"- [x] x\n- [ ] y\n")
        undo(doc2)
        self.assertEqual(doc2.read_bytes(), b"- [ ] x\n- [ ] y\n")

        # (c) Outside edit between two implicit undo() calls raises FileChangedError,
        # leaves stack depth unchanged, and leaves outside edit intact.
        doc3 = self._write_bytes("outside_between_undos.md", b"- [ ] one\n- [ ] two\n")
        set_task(doc3, line=0, checked=True)
        set_task(doc3, line=1, checked=True)
        undo(doc3)
        self.assertEqual(doc3.read_bytes(), b"- [x] one\n- [ ] two\n")
        stack = _UNDO_STACKS[str(doc3.resolve())]
        depth_before = len(stack)
        self.assertEqual(depth_before, 1)

        doc3.write_bytes(b"- [x] one\n- [ ] two\nOutside edit.\n")
        with self.assertRaises(FileChangedError):
            undo(doc3)
        self.assertEqual(len(stack), depth_before)
        self.assertEqual(doc3.read_bytes(), b"- [x] one\n- [ ] two\nOutside edit.\n")

    def test_resolve_notes_backslash_dates_and_unresolved_attr_boundary(self) -> None:
        doc = self._write_bytes(
            "resolve_edge.md",
            (
                '<!-- imark quote="q" unresolved="keep" resolved="old"\n'
                "Body\n"
                "-->\n"
            ).encode("utf-8"),
        )
        for bad_date in ("2026\\1", "2026\\d", "x\\g<0>y"):
            res = resolve_notes(doc, lines=[0], date=bad_date)
            self.assertEqual(res["resolved_count"], 1)
            text = doc.read_text(encoding="utf-8")
            self.assertIn('unresolved="keep"', text)
            self.assertIn(f'resolved="{bad_date}"', text)
            self.assertEqual(text.count("resolved="), 2)  # unresolved= + resolved=

    def test_unusual_whitespace_blank_and_frontmatter_semantics(self) -> None:
        # \f, \v, \u0085, \u2028 are NOT .whitespaces in Swift -> treated as non-blank.
        for ws in ("\f", "\v", "\u0085", "\u2028"):
            with self.subTest(non_blank=repr(ws)):
                doc = self._write_bytes(
                    "ws_nonblank.md",
                    f"{ws}\nAfter\n".encode("utf-8"),
                )
                insert_note(doc, body="Note", after_line=1, date="2026-11-26T00:00:00Z")
                text = doc.read_text(encoding="utf-8")
                # Because both line 0 and line 1 are non-blank, insert pads both sides.
                self.assertTrue(text.startswith(f"{ws}\n\n<!-- imark"))
                self.assertTrue(text.endswith("-->\n\nAfter\n"))

                # remove_note on a note directly adjacent to ws must NOT eat ws.
                doc_adj = self._write_bytes(
                    "ws_nonblank_adj.md",
                    f"{ws}\n<!-- imark\nNote\n-->\nAfter\n".encode("utf-8"),
                )
                remove_note(doc_adj, start=1, end=3)
                self.assertEqual(doc_adj.read_text(encoding="utf-8"), f"{ws}\nAfter\n")

        # \t, \u00a0, \u3000 ARE .whitespaces in Swift -> treated as blank.
        for ws in ("\t", "\u00a0", "\u3000"):
            with self.subTest(blank=repr(ws)):
                doc = self._write_bytes(
                    "ws_blank.md",
                    f"{ws}\nAfter\n".encode("utf-8"),
                )
                insert_note(doc, body="Note", after_line=1, date="2026-11-26T00:00:00Z")
                text = doc.read_text(encoding="utf-8")
                self.assertTrue(text.startswith(f"{ws}\n<!-- imark"))

                doc_adj = self._write_bytes(
                    "ws_blank_adj.md",
                    f"{ws}\n<!-- imark\nNote\n-->\nAfter\n".encode("utf-8"),
                )
                remove_note(doc_adj, start=1, end=3)
                self.assertEqual(doc_adj.read_text(encoding="utf-8"), "After\n")

        # Frontmatter delimiter with \u0085 is NOT closed frontmatter.
        fm_bad = self._write_bytes("fm_nel.md", "---\ntitle: X\n---\u0085\nBody\n".encode("utf-8"))
        insert_note(fm_bad, body="Top", scope="file", date="2026-11-26T00:00:00Z")
        self.assertTrue(fm_bad.read_text(encoding="utf-8").startswith("<!-- imark"))

    def test_note_span_round_trip_with_fenced_example_above(self) -> None:
        doc = self._write_bytes(
            "span.md",
            (
                "```markdown\n"
                '<!-- imark quote="fenced"\n'
                "Example only\n"
                "-->\n"
                "```\n\n"
                "Real paragraph.\n\n"
                '<!-- imark quote="Real paragraph." by="g" at="2026-11-26T00:00:00Z"\n'
                "Original\n"
                "-->\n\n"
                "Tail.\n"
            ).encode("utf-8"),
        )
        text = doc.read_text(encoding="utf-8")
        parsed = parse_notes(text)
        self.assertEqual(len(parsed), 1)
        start, end = note_span(text, parsed[0]["line"])
        self.assertEqual((start, end), (8, 10))

        r1 = update_note(doc, start=start, end=end, body="Edited", color="green")
        text2 = doc.read_text(encoding="utf-8")
        s2, e2 = note_span(text2, parse_notes(text2)[0]["line"])
        r2 = resolve_notes(doc, lines=[s2], date="2026-11-26", expected=r1["stamp"])
        self.assertEqual(r2["resolved_lines"], [s2])
        remove_note(doc, start=s2, end=e2, expected=r2["stamp"])
        self.assertNotIn("Edited", doc.read_text(encoding="utf-8"))
        self.assertIn("Example only", doc.read_text(encoding="utf-8"))

        with self.assertRaises(ValueError):
            note_span(text, 2)  # fenced example line
        with self.assertRaises(ValueError):
            note_span(text, 999)

    def test_new_file_mode_keyboard_interrupt_cleanup_and_double_bom(self) -> None:
        # (a) New file created by save_document uses 0o666 & ~umask (not 0o600).
        new_doc = self.tmp / "brand_new.md"
        umask = os.umask(0)
        os.umask(umask)
        expected_mode = 0o666 & ~umask
        save_document(new_doc, text="# New\n")
        self.assertEqual(stat.S_IMODE(os.stat(new_doc).st_mode), expected_mode)

        # (b) KeyboardInterrupt during os.replace cleans up temp file without masking.
        with patch("core.safety.os.replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                write_guarded_atomic(new_doc, "# Interrupted\n")
        leftovers = [p for p in self.tmp.iterdir() if ".imark-" in p.name]
        self.assertEqual(leftovers, [])
        self.assertEqual(new_doc.read_text(encoding="utf-8"), "# New\n")

        # (c) Double BOM preserved across mutations and undo.
        double_bom = self._write_bytes("double_bom.md", b"\xef\xbb\xbf\xef\xbb\xbf# Title\n- [ ] Item\n")
        r = set_task(double_bom, line=1, checked=True)
        self.assertEqual(double_bom.read_bytes(), b"\xef\xbb\xbf\xef\xbb\xbf# Title\n- [x] Item\n")
        undo(double_bom, expected=r["stamp"])
        self.assertEqual(double_bom.read_bytes(), b"\xef\xbb\xbf\xef\xbb\xbf# Title\n- [ ] Item\n")

    def test_one_line_note_span_remove_resolve_and_update_lf_crlf(self) -> None:
        # (1) note_span on one-line note followed by content and a second note.
        src = (
            '<!-- imark scope="file" by="g" -->\n'
            "\n"
            "# Heading\n\n"
            "Paragraph.\n\n"
            '<!-- imark quote="Paragraph."\n'
            "Second note\n"
            "-->\n"
            "Tail.\n"
        )
        doc = self._write_bytes("oneline_remove.md", src.encode("utf-8"))
        span = note_span(src, 1)
        self.assertEqual(span, (0, 0))
        remove_note(doc, start=span[0], end=span[1])
        self.assertEqual(
            doc.read_bytes(),
            (
                "# Heading\n\n"
                "Paragraph.\n\n"
                '<!-- imark quote="Paragraph."\n'
                "Second note\n"
                "-->\n"
                "Tail.\n"
            ).encode("utf-8"),
        )
        with self.assertRaises(ValueError):
            note_span('<!-- imark scope="file"\nUnterminated\n', 1)

        # (2a) resolve_notes on one-line note (LF and CRLF) inserts resolved= before '-->'.
        doc_lf = self._write_bytes(
            "oneline_resolve_lf.md",
            b'<!-- imark scope="file" by="g" -->\n\nBody.\n',
        )
        resolve_notes(doc_lf, lines=[0], date="2026-11-26")
        self.assertEqual(
            doc_lf.read_bytes(),
            b'<!-- imark scope="file" by="g" resolved="2026-11-26" -->\n\nBody.\n',
        )
        parsed_lf = parse_notes(doc_lf.read_text(encoding="utf-8"))
        self.assertEqual(parsed_lf[0]["resolved"], "2026-11-26")
        self.assertEqual(note_span(doc_lf.read_text(encoding="utf-8"), parsed_lf[0]["line"]), (0, 0))

        doc_crlf = self._write_bytes(
            "oneline_resolve_crlf.md",
            b'<!-- imark scope="file" by="g" -->\r\n\r\nBody.\r\n',
        )
        resolve_notes(doc_crlf, lines=[0], date="2026-11-26")
        self.assertEqual(
            doc_crlf.read_bytes(),
            b'<!-- imark scope="file" by="g" resolved="2026-11-26" -->\r\n\r\nBody.\r\n',
        )
        parsed_crlf = parse_notes(doc_crlf.read_text(encoding="utf-8"))
        self.assertEqual(parsed_crlf[0]["resolved"], "2026-11-26")
        self.assertEqual(note_span(doc_crlf.read_text(encoding="utf-8"), parsed_crlf[0]["line"]), (0, 0))

        # (2b) update_note on one-line note (LF and CRLF, including colour change).
        doc_upd_lf = self._write_bytes(
            "oneline_update_lf.md",
            b'<!-- imark scope="file" by="g" color="amber" -->\n\nBody.\n',
        )
        s_lf, e_lf = note_span(doc_upd_lf.read_text(encoding="utf-8"), 1)
        update_note(doc_upd_lf, start=s_lf, end=e_lf, body="new", color="blue")
        self.assertEqual(
            doc_upd_lf.read_bytes(),
            b'<!-- imark scope="file" by="g" color="blue"\nnew\n-->\n\nBody.\n',
        )
        text_upd_lf = doc_upd_lf.read_text(encoding="utf-8")
        p_upd_lf = parse_notes(text_upd_lf)
        self.assertEqual(p_upd_lf[0]["body"], "new")
        self.assertEqual(p_upd_lf[0]["color"], "blue")
        self.assertEqual(note_span(text_upd_lf, p_upd_lf[0]["line"]), (0, 2))

        doc_upd_crlf = self._write_bytes(
            "oneline_update_crlf.md",
            b'<!-- imark scope="file" by="g" color="amber" -->\r\n\r\nBody.\r\n',
        )
        s_crlf, e_crlf = note_span(doc_upd_crlf.read_text(encoding="utf-8"), 1)
        update_note(doc_upd_crlf, start=s_crlf, end=e_crlf, body="new", color="green")
        self.assertEqual(
            doc_upd_crlf.read_bytes(),
            b'<!-- imark scope="file" by="g" color="green"\r\nnew\n-->\n\r\nBody.\r\n',
        )
        text_upd_crlf = doc_upd_crlf.read_text(encoding="utf-8")
        p_upd_crlf = parse_notes(text_upd_crlf)
        self.assertEqual(p_upd_crlf[0]["body"], "new")
        self.assertEqual(p_upd_crlf[0]["color"], "green")
        self.assertEqual(note_span(text_upd_crlf, p_upd_crlf[0]["line"]), (0, 2))

    def test_new_file_creation_rejects_concurrent_create_during_fsync(self) -> None:
        target = self.tmp / "concurrent_new.md"
        real_fsync = os.fsync

        def inject_file(fd: int) -> None:
            real_fsync(fd)
            target.write_bytes(b"other writer\n")

        with patch("core.safety.os.fsync", side_effect=inject_file):
            with self.assertRaises(FileChangedError) as ctx:
                save_document(target, text="mine\n")
        self.assertEqual(ctx.exception.code, "fileChanged")
        self.assertEqual(target.read_bytes(), b"other writer\n")
        leftovers = [p for p in self.tmp.iterdir() if ".imark-" in p.name]
        self.assertEqual(leftovers, [])

    def test_read_guarded_text_rejects_hardlink_and_fifo_without_hanging(self) -> None:
        guarded = self._write_bytes(".ssh/secret.md", b"# Secret\n")
        hard = self.tmp / "hard_secret.md"
        os.link(guarded, hard)

        with self.assertRaises(SafetyError):
            read_guarded_text(hard)
        with self.assertRaises(SafetyError):
            insert_note(hard, body="nope")
        with self.assertRaises(SafetyError):
            save_document(hard, text="# overwrite\n")

        fifo_md = self.tmp / "x.md"
        os.mkfifo(fifo_md)
        exc_box: list[BaseException] = []

        def _read_fifo() -> None:
            try:
                read_guarded_text(fifo_md)
            except BaseException as exc:  # pragma: no cover
                exc_box.append(exc)

        t = threading.Thread(target=_read_fifo, daemon=True)
        t.start()
        t.join(timeout=5.0)
        if t.is_alive():
            try:
                fd = os.open(fifo_md, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
            t.join(timeout=2.0)
            self.fail("read_guarded_text hung on FIFO x.md")
        self.assertEqual(len(exc_box), 1)
        self.assertIsInstance(exc_box[0], UnreadableError)

    def test_core_concurrent_case_alias_mutations_do_not_lose_updates(self) -> None:
        doc = self._write_bytes("core_alias.md", b"# Core Alias\n\nAlpha.\n")
        alias = self.tmp / "CORE_ALIAS.MD"
        if not alias.exists():
            self.skipTest("filesystem is case-sensitive")

        successes = 0
        for trial in range(30):
            _, _, _, stamp = read_guarded_text(doc)
            barrier = threading.Barrier(2)
            results: list[str] = []
            lock = threading.Lock()

            def _worker(target_path: Path, idx: int) -> None:
                barrier.wait(timeout=5.0)
                try:
                    insert_note(target_path, quote="Alpha.", body=f"core-{trial}-{idx}", after_line=2, expected=stamp)
                    outcome = "ok"
                except FileChangedError:
                    outcome = "conflict"
                with lock:
                    results.append(outcome)

            t1 = threading.Thread(target=_worker, args=(doc, 0))
            t2 = threading.Thread(target=_worker, args=(alias, 1))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(results), ["conflict", "ok"], f"trial {trial}: {results}")
            successes += 1

        notes = parse_notes(doc.read_text(encoding="utf-8"))
        self.assertEqual(len(notes), successes)

    def test_core_concurrent_unicode_normalization_alias_mutations_do_not_lose_updates(self) -> None:
        nfc_name = unicodedata.normalize("NFC", "café.md")
        nfd_name = unicodedata.normalize("NFD", "café.md")
        doc = self._write_bytes(nfc_name, b"# Core NFD Alias\n\nAlpha.\n")
        alias = self.tmp / nfd_name
        try:
            same = os.path.samefile(doc, alias)
        except OSError:
            same = False
        if not same:
            self.skipTest("filesystem does not alias NFC and NFD filenames")

        successes = 0
        for trial in range(40):
            _, _, _, stamp = read_guarded_text(doc)
            barrier = threading.Barrier(2)
            results: list[str] = []
            lock = threading.Lock()

            def _worker(target_path: Path, idx: int) -> None:
                barrier.wait(timeout=5.0)
                try:
                    insert_note(target_path, quote="Alpha.", body=f"nfd-core-{trial}-{idx}", after_line=2, expected=stamp)
                    outcome = "ok"
                except FileChangedError:
                    outcome = "conflict"
                with lock:
                    results.append(outcome)

            t1 = threading.Thread(target=_worker, args=(doc, 0))
            t2 = threading.Thread(target=_worker, args=(alias, 1))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(results), ["conflict", "ok"], f"trial {trial}: {results}")
            successes += 1

        notes = parse_notes(doc.read_text(encoding="utf-8"))
        self.assertEqual(len(notes), successes)


if __name__ == "__main__":
    unittest.main()
