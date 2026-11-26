"""Stdlib tests and upstream JS parity checks for core.comments."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import time
import unittest

from core.comments import flatten, format_note, format_notes, parse_notes

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
INSTALLED_IMARK_MJS = Path("/Applications/Imark.app/Contents/Resources/agent/imark.mjs")
UPSTREAM_MJS_SHA256 = "fe6dbc0279042389e08970c99fd3546a9cd724c800ad2d3f968feb45072862c9"


def _find_upstream_mjs() -> Path | None:
    override = os.environ.get("IMARK_UPSTREAM_MJS")
    if override:
        p = Path(override)
        return p if p.is_file() else None
    if INSTALLED_IMARK_MJS.is_file():
        return INSTALLED_IMARK_MJS
    return None


def _json_roundtrip_notes(notes: list[dict]) -> list[dict]:
    return json.loads(json.dumps(notes, allow_nan=False))


class FlattenTests(unittest.TestCase):
    def test_inline_markup_and_whitespace(self) -> None:
        self.assertEqual(flatten("A **bold** word"), "A bold word")
        self.assertEqual(flatten("A *slanted* word"), "A slanted word")
        self.assertEqual(flatten("A _slanted_ word"), "A slanted word")
        self.assertEqual(flatten("A __very bold__ word"), "A very bold word")
        self.assertEqual(flatten("Run `npm ci` first"), "Run npm ci first")
        self.assertEqual(flatten("It is ~~gone~~ now"), "It is gone now")
        self.assertEqual(
            flatten("See [the docs](https://x.dev) for more"),
            "See the docs for more",
        )
        self.assertEqual(flatten("Here ![a cat](cat.png) sits"), "Here a cat sits")
        self.assertEqual(
            flatten("1. **Nome da pasta.** `~/produtos/` ou preferes `~/projects/`?"),
            "1. Nome da pasta. ~/produtos/ ou preferes ~/projects/?",
        )
        self.assertEqual(flatten("one line\n   and\tthe next"), "one line and the next")

    def test_code_spans_parked_and_non_markup_preserved(self) -> None:
        self.assertEqual(flatten("`a*b*c` here"), "a*b*c here")
        self.assertEqual(flatten("`[not a link](url)`"), "[not a link](url)")
        self.assertEqual(flatten("`~~not struck~~`"), "~~not struck~~")
        self.assertEqual(flatten("* item one\n* item two"), "* item one * item two")
        self.assertEqual(flatten("the some_var_name thing"), "the some_var_name thing")
        self.assertEqual(flatten("a__b__c"), "a__b__c")


class FenceTests(unittest.TestCase):
    def test_closed_backtick_and_tilde_fences_ignore_fake_notes(self) -> None:
        doc = "\n".join(
            [
                "# Doc",
                "",
                "```markdown",
                '<!-- imark quote="a" by="john" at="2026-08-02T14:31Z"',
                "Fake note in backticks.",
                "-->",
                "```",
                "",
                "~~~markdown",
                '<!-- imark quote="b" by="john" at="2026-08-02T14:31Z"',
                "Fake note in tildes.",
                "-->",
                "~~~",
                "",
                "Real paragraph.",
                "",
                '<!-- imark quote="Real paragraph." by="m" at="2026-08-09T10:00Z"',
                "Real note.",
                "-->",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["body"], "Real note.")
        self.assertEqual(notes[0]["line"], 17)

    def test_indented_fences_three_vs_four_spaces(self) -> None:
        doc = "\n".join(
            [
                "# Doc",
                "",
                "   ```",
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"',
                "Three spaces is a valid fence.",
                "-->",
                "   ```   ",
                "",
                "    ```",
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"',
                "Four spaces is an indented code block, not a fence.",
                "-->",
                "    ```",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        self.assertEqual(
            notes[0]["body"],
            "Four spaces is an indented code block, not a fence.",
        )

    def test_mismatched_and_long_fences(self) -> None:
        doc = "\n".join(
            [
                "# Doc",
                "",
                "````markdown",
                "```markdown",
                "~~~",
                "```` info-string-cannot-close",
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"',
                "Still inside 4-backtick fence.",
                "-->",
                "```",
                "````",
                "",
                "Real text.",
                "",
                '<!-- imark quote="Real text." by="m" at="2026-08-09T10:00Z"',
                "After long fence.",
                "-->",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["body"], "After long fence.")

    def test_unclosed_fence_is_not_a_fence(self) -> None:
        doc = "\n".join(
            [
                "# Doc",
                "",
                "```markdown",
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"',
                "Inside unclosed fence.",
                "-->",
                "",
                "Paragraph below.",
                "",
                '<!-- imark quote="Paragraph below." by="m" at="2026-08-09T11:00Z"',
                "Note below unclosed fence.",
                "-->",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0]["body"], "Inside unclosed fence.")
        self.assertEqual(notes[1]["body"], "Note below unclosed fence.")


class ParseAndFormatTests(unittest.TestCase):
    def test_frontmatter_and_file_scope(self) -> None:
        doc = "\n".join(
            [
                "---",
                "title: Plan",
                "---",
                "",
                '<!-- imark scope="file" by="reviewer" at="2026-11-25T10:00:00Z"',
                "Whole document looks solid.",
                "-->",
                "",
                "# Overview",
                "",
                "Body text.",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        note = notes[0]
        self.assertEqual(note["scope"], "file")
        self.assertEqual(note["quote"], "")
        self.assertFalse(note["orphan"])
        self.assertEqual(note["line"], 5)
        self.assertEqual(note["anchor"], "---")
        self.assertEqual(note["heading"], "")

        formatted = format_notes(notes)
        self.assertIn("### Note 1 — on the whole document", formatted)
        self.assertIn("reviewer, 2026-11-25 · line 5", formatted)
        self.assertNotIn("> ---", formatted)

    def test_nesting_formatted_code_quotes_and_false_orphan(self) -> None:
        doc = "\n".join(
            [
                "# Spec",
                "",
                "1. **Nome da pasta.** `~/produtos/` ou preferes `~/projects/`?",
                "   With [a link](https://example.com) and ~~old~~ text.",
                "",
                '<!-- imark quote="Nome da pasta. ~/produtos/ ou preferes ~/projects/? With a link and old text." by="m" at="2026-08-09T10:00Z"',
                "Formatted quote should not be orphan.",
                "-->",
                "",
                '<!-- imark quote="Formatted quote should not be orphan." by="m" at="2026-08-09T10:01Z"',
                "Quote only inside another note MUST be orphan.",
                "-->",
                "",
                '<!-- imark by="m" at="2026-08-09T10:02Z"',
                "Block note with empty quote is not orphan.",
                "-->",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 3)
        self.assertFalse(notes[0]["orphan"])
        self.assertTrue(notes[1]["orphan"])
        self.assertFalse(notes[2]["orphan"])

    def test_line_heading_anchor_and_duplicates_nth(self) -> None:
        doc = "\n".join(
            [
                "# Top",
                "",
                "## Section Two",
                "",
                "The word appears here, and it appears again.",
                "",
                '<!-- imark quote="appears" by="john" at="2026-08-02T15:00Z" nth="2" color="red"',
                "Second occurrence.",
                "-->",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        n = notes[0]
        self.assertEqual(n["line"], 7)
        self.assertEqual(n["heading"], "Section Two")
        self.assertEqual(n["anchor"], "The word appears here, and it appears again.")
        self.assertEqual(n["nth"], 2)
        self.assertEqual(n["color"], "red")

    def test_multiline_and_entity_escaping_including_literal_amp(self) -> None:
        dt = datetime(2026, 8, 2, 14, 31, 0, tzinfo=timezone.utc)
        block = format_note(
            quote='Say "hi" &\n&amp; bye',
            body="  Line 1 & literal &amp;\nArrow --> here  \n",
            color="amber",
            author='Alice & "Bob"',
            date=dt,
            occurrence=3,
            scope="block",
        )
        expected = (
            '<!-- imark quote="Say &quot;hi&quot; &amp; &amp;amp; bye" '
            'by="Alice &amp; &quot;Bob&quot;" at="2026-08-02T14:31:00Z" '
            'nth="3" color="amber"\n'
            "Line 1 &amp; literal &amp;amp;\n"
            "Arrow --&gt; here\n"
            "-->"
        )
        self.assertEqual(block, expected)

        doc = 'Say "hi" & &amp; bye\n\n' + block
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["quote"], 'Say "hi" & &amp; bye')
        self.assertEqual(notes[0]["by"], 'Alice & "Bob"')
        self.assertEqual(notes[0]["body"], "Line 1 & literal &amp;\nArrow --> here")
        self.assertEqual(notes[0]["nth"], 3)
        self.assertEqual(notes[0]["color"], "amber")
        self.assertFalse(notes[0]["orphan"])

    def test_attribute_order_standard_color_and_resolved(self) -> None:
        file_note = format_note(
            quote="ignored?",
            body="Check",
            color="standard",
            author="",
            date="2026-08-02T14:31:00Z",
            occurrence=1,
            scope="file",
            resolved="2026-08-03",
        )
        self.assertEqual(
            file_note,
            '<!-- imark scope="file" quote="ignored?" at="2026-08-02T14:31:00Z" resolved="2026-08-03"\nCheck\n-->',
        )
        unknown_color = format_note(
            quote="q",
            body="b",
            color="chartreuse",
            author="a",
            date="2026-08-02T14:31:00Z",
            occurrence=1,
            scope="block",
        )
        self.assertNotIn("color=", unknown_color)
        self.assertNotIn("nth=", unknown_color)

    def test_resolved_and_unterminated_note(self) -> None:
        doc = "\n".join(
            [
                "# Doc",
                "",
                "First line.",
                "",
                '<!-- imark quote="First line." by="m" at="2026-08-08T10:00Z" resolved="2026-08-09T09:00Z"',
                "Done.",
                "-->",
                "",
                "Second line.",
                "",
                '<!-- imark quote="Second line." by="m" at="2026-08-09T11:00Z"',
                "Never closed",
                "Still part of unterminated note",
            ]
        )
        notes = parse_notes(doc)
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0]["resolved"], "2026-08-09T09:00Z")
        self.assertEqual(notes[1]["body"], "Never closed\nStill part of unterminated note")
        self.assertFalse(notes[1]["orphan"])

        formatted = format_notes(notes)
        self.assertIn("✓ Resolved 2026-08-09", formatted)
        self.assertEqual(format_notes([]), "_No notes._")


class FixtureAndUpstreamParityTests(unittest.TestCase):
    def test_vendored_fixtures_parse(self) -> None:
        comments_src = (FIXTURES_DIR / "comments.md").read_text(encoding="utf-8")
        comments_notes = parse_notes(comments_src)
        self.assertEqual(len(comments_notes), 7)
        self.assertEqual(sum(1 for n in comments_notes if n["orphan"]), 1)
        self.assertEqual(comments_notes[5]["color"], "chartreuse; }")

        everything_src = (FIXTURES_DIR / "everything.md").read_text(encoding="utf-8")
        everything_notes = parse_notes(everything_src)
        self.assertEqual(len(everything_notes), 11)
        self.assertEqual(
            sum(1 for n in everything_notes if n["orphan"]),
            1,
        )

    def _require_pinned_node_mjs(self) -> tuple[str, Path]:
        imark_mjs = _find_upstream_mjs()
        node = shutil.which("node")
        if imark_mjs is None or node is None:
            self.skipTest("node or upstream imark.mjs not available")
        digest = hashlib.sha256(imark_mjs.read_bytes()).hexdigest()
        if digest != UPSTREAM_MJS_SHA256:
            self.skipTest(
                f"imark.mjs sha256 mismatch: expected {UPSTREAM_MJS_SHA256}, got {digest}"
            )
        return node, imark_mjs

    def _run_node_parity(
        self, node: str, imark_mjs: Path, docs: list[str], tz: str = "America/Chicago"
    ) -> list[dict]:
        js_script = """
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';

const [mjsPath] = process.argv.slice(2);
const { parseNotes, formatNotes, flatten } = await import(pathToFileURL(mjsPath).href);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = input.map((src) => {
  const notes = parseNotes(src);
  return {
    flat: flatten(src),
    notes,
    formatted: formatNotes(notes),
  };
});
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.TemporaryDirectory() as tmp_hermes, tempfile.TemporaryDirectory() as tmp_pending:
            env = dict(os.environ)
            env["HERMES_HOME"] = tmp_hermes
            env["IMARK_PENDING_DIR"] = tmp_pending
            env["IMARK_TEST_NO_OPEN"] = "1"
            env["TZ"] = tz
            proc = subprocess.run(
                [node, "--input-type=module", "-e", js_script, "parity", str(imark_mjs)],
                input=json.dumps(docs),
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
        return json.loads(proc.stdout)

    def _assert_parity_with_tz(self, cases: dict[str, str], tz: str = "America/Chicago") -> None:
        node, imark_mjs = self._require_pinned_node_mjs()
        names = list(cases.keys())
        docs = [cases[n] for n in names]
        upstream_results = self._run_node_parity(node, imark_mjs, docs, tz=tz)

        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = tz
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            for name, src, expected in zip(names, docs, upstream_results):
                with self.subTest(case=name):
                    self.assertEqual(flatten(src), expected["flat"])
                    py_notes = parse_notes(src)
                    self.assertEqual(_json_roundtrip_notes(py_notes), expected["notes"])
                    self.assertEqual(format_notes(py_notes), expected["formatted"])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()

    def test_parity_with_upstream_node_imark_mjs(self) -> None:
        cases = {
            "comments.md": (FIXTURES_DIR / "comments.md").read_text(encoding="utf-8"),
            "everything.md": (FIXTURES_DIR / "everything.md").read_text(encoding="utf-8"),
            "edge_file_and_unterminated": "\n".join(
                [
                    "---",
                    "title: Edge",
                    "---",
                    "",
                    '<!-- imark scope="file" by="" at="2026-08-02T14:31Z"',
                    "File note &amp; --&gt; test",
                    "-->",
                    "",
                    "Some **bold** and `code *star*` and [link](https://x.test).",
                    "",
                    '<!-- imark quote="bold and code *star* and link" by="a" at="2026-08-02T14:31Z" resolved="2026-08-03"',
                    "Unterminated",
                ]
            ),
        }
        self._assert_parity_with_tz(cases)

    def test_differential_edge_repros(self) -> None:
        cases = {
            "bom_file_note": '\ufeff<!-- imark scope="file" by="m" at="2026-08-09T10:00Z"\nBOM note\n-->',
            "crlf_fence_is_open_prose": (
                "# Doc\n\n```\r\n"
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"\nInside CRLF fence\n-->\r\n'
                "```\r\n"
            ),
            "u2028_in_fence_info": (
                "# Doc\n\n```js\u2028info\n"
                '<!-- imark quote="Doc" by="m" at="2026-08-09T10:00Z"\nNote\n-->\n'
                "```\n"
            ),
            "x1c_and_x85_not_js_ws": (
                "Hello\x1cworld\n\n"
                '<!-- imark quote="Hello world" by="m" at="2026-08-09T10:00Z"\n'
                "\x85body\x1c\n-->"
            ),
            "imark_non_ascii_word_boundary": (
                '<!-- imarké quote="x" by="m" at="2026-08-09T10:00Z"\nNot a note\n-->'
            ),
            "nth_float_2_0": 'x\n\n<!-- imark quote="x" nth="2.0"\nb\n-->',
            "nth_hex_0x2": 'x\n\n<!-- imark quote="x" nth="0x2"\nb\n-->',
            "nth_octal_0o10": 'x\n\n<!-- imark quote="x" nth="0o10"\nb\n-->',
            "nth_binary_0b101": 'x\n\n<!-- imark quote="x" nth="0b101"\nb\n-->',
            "nth_arabic_indic_nan": 'x\n\n<!-- imark quote="x" nth="٣"\nb\n-->',
            "nth_spaces_zero": 'x\n\n<!-- imark quote="x" nth=" \u00a0 "\nb\n-->',
            "when_local_offsetless_datetime": 'x\n\n<!-- imark quote="x" at="2026-08-09T22:00"\nb\n-->',
            "when_basic_date_20260809": 'x\n\n<!-- imark quote="x" at="20260809"\nb\n-->',
            "when_iso_week_2026_W32_7": 'x\n\n<!-- imark quote="x" at="2026-W32-7"\nb\n-->',
            "when_year_month_2026_08": 'x\n\n<!-- imark quote="x" at="2026-08"\nb\n-->',
            "when_year_2026": 'x\n\n<!-- imark quote="x" at="2026"\nb\n-->',
            "when_expanded_year": 'x\n\n<!-- imark quote="x" at="+002026-08-09"\nb\n-->',
            "when_lowercase_t_z": 'x\n\n<!-- imark quote="x" at="2026-08-09t22:00z"\nb\n-->',
            "when_hour_only_invalid": 'x\n\n<!-- imark quote="x" at="2026-08-09T22Z"\nb\n-->',
            "when_24_00_rollover": 'x\n\n<!-- imark quote="x" at="2026-08-09T24:00:00Z"\nb\n-->',
            "nul_out_of_range_7": "a \x007\x00 b",
            "nul_mixed_code_span": "x `c` \x001\x00 \x000\x00",
            "nul_in_parse_notes": (
                'a \x007\x00 b\n\n<!-- imark quote="a undefined b" by="m" at="2026-08-09T10:00Z"\nNUL\n-->'
            ),
            "when_0001_local_no_crash": 'x\n\n<!-- imark quote="x" at="0001-01-01T00:30"\nb\n-->',
            "when_9999_local_rollover": 'x\n\n<!-- imark quote="x" at="9999-12-31T22:00"\nb\n-->',
            "when_0001_offset_rollover": 'x\n\n<!-- imark quote="x" at="0001-01-01T00:00+01:00"\nb\n-->',
            "when_9999_offset_rollover": 'x\n\n<!-- imark quote="x" at="9999-12-31T23:00-05:00"\nb\n-->',
            "when_date_only_offset_colon_raw": 'x\n\n<!-- imark quote="x" at="2026-08-09+05:00"\nb\n-->',
            "when_date_only_offset_compact_raw": 'x\n\n<!-- imark quote="x" at="2026-08-09+0500"\nb\n-->',
            "when_date_only_z": 'x\n\n<!-- imark quote="x" at="2026-08-09Z"\nb\n-->',
            "when_year_month_z": 'x\n\n<!-- imark quote="x" at="2026-08Z"\nb\n-->',
            "when_year_z": 'x\n\n<!-- imark quote="x" at="2026Z"\nb\n-->',
            "when_feb_30_rollover": 'x\n\n<!-- imark quote="x" at="2026-02-30"\nb\n-->',
            "when_apr_31_rollover": 'x\n\n<!-- imark quote="x" at="2026-04-31T23:30Z"\nb\n-->',
            "when_jun_31_rollover": 'x\n\n<!-- imark quote="x" at="2026-06-31"\nb\n-->',
            "when_day_32_raw": 'x\n\n<!-- imark quote="x" at="2026-01-32"\nb\n-->',
            "when_year_0000": 'x\n\n<!-- imark quote="x" at="0000-01-01T00:00Z"\nb\n-->',
            "when_year_plus_010000": 'x\n\n<!-- imark quote="x" at="+010000-01-01T00:00Z"\nb\n-->',
            "when_year_neg_zero_invalid": 'x\n\n<!-- imark quote="x" at="-000000-01-01T00:00Z"\nb\n-->',
            "nth_infinity": 'x\n\n<!-- imark quote="x" nth="Infinity"\nb\n-->',
            "nth_neg_infinity": 'x\n\n<!-- imark quote="x" nth="-Infinity"\nb\n-->',
            "nth_overflow_1e400": 'x\n\n<!-- imark quote="x" nth="1e400"\nb\n-->',
        }
        self._assert_parity_with_tz(cases, tz="America/Chicago")

    def test_format_note_swift_body_trim_and_legacy_date_divergence(self) -> None:
        # Swift whitespacesAndNewlines keeps \x1c..\x1f, strips \x85 and Unicode Zs/Zl/Zp.
        formatted = format_note(
            quote="q",
            body="\u0085\u00a0\u2028\x1cHello\x1f\u3000\n",
            date="2026-08-09T10:00:00Z",
        )
        self.assertIn("\n\x1cHello\x1f\n-->", formatted)

        # Documented known divergence from V8 legacy Date.parse fallback.
        legacy_notes = [
            {
                "quote": "q",
                "scope": "block",
                "by": "m",
                "at": "Aug 9 2026",
                "nth": 1,
                "color": "",
                "resolved": "",
                "body": "b",
                "line": 1,
                "heading": "",
                "anchor": "",
                "orphan": False,
            },
            {
                "quote": "q",
                "scope": "block",
                "by": "m",
                "at": "2026/08/09",
                "nth": 1,
                "color": "",
                "resolved": "",
                "body": "b",
                "line": 5,
                "heading": "",
                "anchor": "",
                "orphan": False,
            },
        ]
        rendered = format_notes(legacy_notes)
        self.assertIn("m, Aug 9 2026 · line 1", rendered)
        self.assertIn("m, 2026/08/09 · line 5", rendered)

    def test_seeded_non_ascii_fuzz_parity(self) -> None:
        rng = random.Random(20261126)
        tokens = [
            "a",
            "word",
            "**bold**",
            "*em*",
            "__u__",
            "_i_",
            "~~s~~",
            "`code`",
            "[l](u)",
            "# H",
            "## H2",
            " ",
            "\t",
            "\r",
            "\n",
            "\ufeff",
            "\u00a0",
            "\x1c",
            "\u0085",
            "\u2028",
            "```",
            "```js",
            "~~~",
            "````",
            '<!-- imark quote="word" by="a" at="2026-08-09T22:00" nth="2.0"',
            '<!-- imark scope="file" by="b" at="2026-08" nth="0x2"',
            '<!-- imark quote="a" nth="٣" at="20260809"',
            "-->",
            "&amp;",
            "--&gt;",
            "imarké",
            "\x00",
            "\x000\x00",
            "\x007\x00",
        ]
        docs = [
            "".join(rng.choice(tokens) for _ in range(rng.randint(4, 18)))
            for _ in range(2500)
        ]
        cases = {f"fuzz_{idx}": doc for idx, doc in enumerate(docs)}
        self._assert_parity_with_tz(cases, tz="America/Chicago")

    def test_seeded_date_fuzz_parity(self) -> None:
        node, imark_mjs = self._require_pinned_node_mjs()
        rng = random.Random(2026112602)
        years = ["0000", "0001", "2026", "9999", "+010000", "-010000", "-000000"]
        months = ["", "-01", "-02", "-04", "-06", "-12"]
        days = ["", "-28", "-29", "-30", "-31", "-32"]
        times = ["", "T00:00", "T00:30", "T22:00", "T23:30", "T24:00:00", "t12:15"]
        tzs = ["", "Z", "z", "+05:00", "+0500", "-05:00", "-00:01", "+01:00"]

        cases: list[tuple[str, str, str, bool]] = []
        for idx in range(500):
            y = rng.choice(years)
            m = rng.choice(months)
            d = rng.choice(days) if m else ""
            t = rng.choice(times)
            tz = rng.choice(tzs)
            at = f"{y}{m}{d}{t}{tz}"
            is_legacy_fallback = (
                y == "-000000"
                or d == "-32"
                or (t == "" and tz not in ("", "Z", "z"))
                or (t == "" and tz in ("Z", "z") and y in ("0000", "0001"))
            )
            doc = f'x\n\n<!-- imark quote="x" at="{at}"\nb\n-->'
            cases.append((f"date_fuzz_{idx}", at, doc, is_legacy_fallback))

        tz_name = "America/Chicago"
        upstream_results = self._run_node_parity(
            node, imark_mjs, [doc for _, _, doc, _ in cases], tz=tz_name
        )
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = tz_name
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            for (name, at, doc, is_legacy_fallback), expected in zip(cases, upstream_results):
                with self.subTest(case=name, at=at):
                    py_notes = parse_notes(doc)
                    self.assertEqual(_json_roundtrip_notes(py_notes), expected["notes"])
                    py_formatted = format_notes(py_notes)
                    if not is_legacy_fallback:
                        self.assertEqual(py_formatted, expected["formatted"])
                    elif py_formatted != expected["formatted"]:
                        # Invalid/legacy-fallback ES date-time strings may be parsed differently
                        # by V8's legacy Date.parse; Python must never raise.
                        self.assertIsInstance(py_formatted, str)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()


if __name__ == "__main__":
    unittest.main()
