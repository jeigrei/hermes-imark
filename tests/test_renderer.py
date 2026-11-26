"""Headless browser and build verification tests for the sandboxed Imark guest renderer."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
RENDERER_DIR = REPO_ROOT / "renderer"
DIST_DIR = RENDERER_DIR / "dist"
SHELL_HTML = DIST_DIR / "shell.html"

TINY_PNG_B64 = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _host_html(shell_html: str) -> str:
    # Escape </script in shell_html? No, pass as JSON string in script or set srcdoc via JSON!
    import json
    shell_json = json.dumps(shell_html).replace("</", "<\\/")
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8" /></head>
<body>
<script>
  window.__messages = [];
  window.addEventListener('message', (event) => {{
    const frame = document.getElementById('guest');
    if (frame && event.source === frame.contentWindow) {{
      window.__messages.push(event.data);
    }}
  }});
  window.__sendToGuest = (msg) => {{
    document.getElementById('guest').contentWindow.postMessage(msg, '*');
  }};
  const iframe = document.createElement('iframe');
  iframe.id = 'guest';
  iframe.sandbox = 'allow-scripts';
  iframe.style.cssText = 'width:900px;height:700px;border:0;';
  iframe.srcdoc = {shell_json};
  document.body.appendChild(iframe);
</script>
</body>
</html>"""


class RendererBuildTests(unittest.TestCase):
    def test_dist_artifacts_unminified_licenses_size_and_no_symlinks(self) -> None:
        required = [
            DIST_DIR / "shell.html",
            DIST_DIR / "bundle.js",
            DIST_DIR / "bundle.css",
            DIST_DIR / "mermaid.js",
            DIST_DIR / "THIRD-PARTY.md",
            DIST_DIR / "LICENSE",
            RENDERER_DIR / "LICENSE",
            RENDERER_DIR / "THIRD-PARTY.md",
            RENDERER_DIR / "MESSAGES.md",
        ]
        for path in required:
            self.assertTrue(path.is_file(), f"Missing artifact: {path}")

        bundle_js = (DIST_DIR / "bundle.js").read_text(encoding="utf-8")
        mermaid_js = (DIST_DIR / "mermaid.js").read_text(encoding="utf-8")
        self.assertGreater(bundle_js.count("\n"), 500, "bundle.js appears minified")
        self.assertGreater(mermaid_js.count("\n"), 1000, "mermaid.js appears minified")
        self.assertIn("function selectionInfo", bundle_js)
        self.assertIn("function extractComments", bundle_js)

        shell_text = SHELL_HTML.read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 Miguel Silva", shell_text)
        self.assertIn("Content-Security-Policy", shell_text)
        self.assertIn("default-src 'none'", shell_text)
        self.assertIn("<style>", shell_text)
        self.assertIn("<script>", shell_text)
        self.assertNotIn('<script src="', shell_text)
        self.assertNotIn('<link rel="stylesheet"', shell_text)

        # Verify CSP script-src has no 'unsafe-inline' and hashes match exact inline script bodies
        csp_match = re.search(r'<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"', shell_text)
        assert csp_match is not None, "Missing CSP meta tag"
        csp_val = csp_match.group(1)
        script_src_match = re.search(r"script-src\s+([^;]+)", csp_val)
        assert script_src_match is not None, "Missing script-src directive"
        script_src = script_src_match.group(1)
        self.assertNotIn("'unsafe-inline'", script_src)

        script_bodies = re.findall(r"<script>([\s\S]*?)</script>", shell_text)
        self.assertEqual(len(script_bodies), 2)
        expected_hashes = [
            f"'sha256-{base64.b64encode(hashlib.sha256(body.encode('utf-8')).digest()).decode('ascii')}'"
            for body in script_bodies
        ]
        self.assertEqual(script_src.split(), expected_hashes)

        third_party = (DIST_DIR / "THIRD-PARTY.md").read_text(encoding="utf-8")
        self.assertIn("markdown-it", third_party)
        self.assertIn("highlight.js", third_party)
        self.assertIn("katex", third_party)
        self.assertNotIn("No licence text", third_party)

        # Verify no internal symlinks, no binary files, and repo < 64MB (excluding .git and node_modules)
        total_bytes = 0
        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__")]
            for name in dirs + files:
                full = Path(root) / name
                self.assertFalse(full.is_symlink(), f"Internal symlink found: {full}")
            for name in files:
                full = Path(root) / name
                total_bytes += full.stat().st_size
                raw = full.read_bytes()
                self.assertNotIn(b"\x00", raw, f"Binary file found in repo: {full}")

        self.assertLess(total_bytes, 64 * 1024 * 1024, f"Repo size {total_bytes} exceeds 64MB")

    def test_reproducible_build_matches_committed_dist(self) -> None:
        if os.environ.get("IMARK_SKIP_REPRO_BUILD"):
            self.skipTest("IMARK_SKIP_REPRO_BUILD set")
        if shutil.which("npm") is None:
            self.skipTest("npm not available")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_renderer = Path(tmp) / "renderer"
            shutil.copytree(
                RENDERER_DIR,
                tmp_renderer,
                ignore=shutil.ignore_patterns("dist", "node_modules"),
            )
            subprocess.run(["npm", "ci", "--ignore-scripts"], cwd=tmp_renderer, check=True, capture_output=True, text=True)
            subprocess.run(["npm", "run", "build"], cwd=tmp_renderer, check=True, capture_output=True, text=True)

            built_dist = tmp_renderer / "dist"
            committed_files = sorted(p.name for p in DIST_DIR.iterdir() if p.is_file())
            built_files = sorted(p.name for p in built_dist.iterdir() if p.is_file())
            self.assertEqual(built_files, committed_files)

            for name in committed_files:
                committed_sha = hashlib.sha256((DIST_DIR / name).read_bytes()).hexdigest()
                built_sha = hashlib.sha256((built_dist / name).read_bytes()).hexdigest()
                self.assertEqual(built_sha, committed_sha, f"Rebuilt {name} differs from committed dist/{name}")


class RendererBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._old_hermes = os.environ.get("HERMES_HOME")
        cls._old_pending = os.environ.get("IMARK_PENDING_DIR")
        os.environ["HERMES_HOME"] = os.path.join(cls._tmp.name, "hermes")
        os.environ["IMARK_PENDING_DIR"] = os.path.join(cls._tmp.name, "pending")

        cls._host_path = Path(cls._tmp.name) / "host.html"
        cls._host_path.write_text(_host_html(SHELL_HTML.read_text(encoding="utf-8")), encoding="utf-8")

        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._browser.close()
        cls._pw.stop()
        if cls._old_hermes is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = cls._old_hermes
        if cls._old_pending is None:
            os.environ.pop("IMARK_PENDING_DIR", None)
        else:
            os.environ["IMARK_PENDING_DIR"] = cls._old_pending
        cls._tmp.cleanup()

    def _open_guest(self):
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        external_requests = []
        console_errors = []
        page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
        page.on("console", lambda msg: console_errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on("request", lambda req: external_requests.append(req.url) if not req.url.startswith(("file://", "data:")) else None)
        page.goto(self._host_path.as_uri())
        try:
            page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=5000)
        except Exception as exc:
            raise AssertionError(f"Guest did not emit ready. Errors: {console_errors}") from exc
        frame = page.frame_locator("#guest")
        return context, page, frame, external_requests

    def _render_doc(self, page, markdown: str, **kwargs) -> list[dict]:
        page.evaluate("() => { window.__messages = []; }")
        payload = {"type": "render", "markdown": markdown, "path": "/docs/test.md", **kwargs}
        page.evaluate("(msg) => window.__sendToGuest(msg)", payload)
        page.wait_for_function("() => window.__messages.some(m => m.type === 'rendered')")
        return page.evaluate("() => window.__messages")

    def test_selection_across_inline_spans_and_five_colors(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "Hello **bold** and *italic* world.\n")
            guest_frame = page.frames[1]
            guest_frame.evaluate(
                """() => {
                  const p = document.querySelector('#content p');
                  const strong = p.querySelector('strong').firstChild;
                  const em = p.querySelector('em').firstChild;
                  const range = document.createRange();
                  range.setStart(strong, 0);
                  range.setEnd(em, em.data.length);
                  const sel = window.getSelection();
                  sel.removeAllRanges();
                  sel.addRange(range);
                }"""
            )
            popover = frame.locator(".comment-popover")
            popover.wait_for(state="visible", timeout=3000)
            frame.locator(".cp-trigger").click()
            frame.locator(".cp-input").wait_for(state="visible", timeout=2000)

            for color in ("standard", "amber", "green", "blue", "red"):
                self.assertEqual(frame.locator(f".cp-color[data-color='{color}']").count(), 1)

            frame.locator(".cp-color[data-color='amber']").click()
            textarea = frame.locator(".cp-input")
            textarea.fill("Check phrasing")
            page.evaluate("() => { window.__messages = []; }")
            textarea.press("Enter")

            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentInsert")
            self.assertEqual(msg["quote"], "bold and italic")
            self.assertEqual(msg["color"], "amber")
            self.assertEqual(msg["body"], "Check phrasing")
            self.assertEqual(msg["occurrence"], 1)
            self.assertEqual(msg["afterLine"], 1)
        finally:
            ctx.close()

    def test_repeated_occurrence_selection(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "alpha beta alpha gamma alpha\n")
            guest_frame = page.frames[1]
            guest_frame.evaluate(
                """() => {
                  const node = document.querySelector('#content p').firstChild;
                  const first = node.data.indexOf('alpha');
                  const second = node.data.indexOf('alpha', first + 1);
                  const range = document.createRange();
                  range.setStart(node, second);
                  range.setEnd(node, second + 5);
                  const sel = window.getSelection();
                  sel.removeAllRanges();
                  sel.addRange(range);
                }"""
            )
            frame.locator(".comment-popover").wait_for(state="visible", timeout=3000)
            frame.locator(".cp-trigger").click()
            frame.locator(".cp-input").wait_for(state="visible", timeout=2000)
            frame.locator(".cp-color[data-color='green']").click()
            frame.locator(".cp-input").fill("Second alpha")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator(".cp-input").press("Enter")

            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentInsert")
            self.assertEqual(msg["quote"], "alpha")
            self.assertEqual(msg["occurrence"], 2)
            self.assertEqual(msg["color"], "green")
        finally:
            ctx.close()

    def test_margin_plus_list_and_table_piece_quote_and_enclosing_after_line(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            md = (
                "- Item one\n"
                "- Item two\n"
                "- Item three\n\n"
                "| Col A | Col B |\n"
                "| --- | --- |\n"
                "| same | x |\n"
                "| same | y |\n"
            )
            self._render_doc(page, md)

            # Hover 2nd list item and click margin +
            li_box = frame.locator("#content ul li").nth(1).bounding_box()
            assert li_box is not None
            page.mouse.move(li_box["x"] + 20, li_box["y"] + li_box["height"] / 2)
            plus = frame.locator(".block-plus")
            plus.wait_for(state="visible", timeout=3000)
            plus.click()

            frame.locator(".comment-popover").wait_for(state="visible", timeout=3000)
            frame.locator(".cp-color[data-color='blue']").click()
            frame.locator(".cp-input").fill("List item note")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator(".cp-input").press("Enter")

            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            list_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentInsert")
            self.assertEqual(list_msg["quote"], "Item two")
            self.assertEqual(list_msg["color"], "blue")
            self.assertEqual(list_msg["occurrence"], 1)
            self.assertEqual(list_msg["afterLine"], 4)  # enclosing <ul> token.map[1] (after list + trailing blank)

            # Hover 2nd row's "same" cell in table and click margin +
            td_box = frame.locator("#content table tbody tr").nth(1).locator("td").first.bounding_box()
            assert td_box is not None
            page.mouse.move(td_box["x"] + 10, td_box["y"] + td_box["height"] / 2)
            plus.wait_for(state="visible", timeout=3000)
            plus.click()

            frame.locator(".comment-popover").wait_for(state="visible", timeout=3000)
            frame.locator(".cp-color[data-color='red']").click()
            frame.locator(".cp-input").fill("Second same cell")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator(".cp-input").press("Enter")

            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            tbl_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentInsert")
            self.assertEqual(tbl_msg["quote"], "same")
            self.assertEqual(tbl_msg["occurrence"], 2)
            self.assertEqual(tbl_msg["color"], "red")
            self.assertEqual(tbl_msg["afterLine"], 8)  # enclosing <table> ends at line 8
        finally:
            ctx.close()

    def test_task_checkbox_message_and_preview_disabled(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "- [ ] First task\n- [x] Done task\n")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator("input.task-list-item-checkbox").first.click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'task')")
            msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "task")
            self.assertEqual(msg["line"], 0)
            self.assertIs(msg["checked"], True)

            # Preview mode disables checkboxes
            self._render_doc(page, "- [ ] First task\n", preview=True)
            self.assertTrue(frame.locator("input.task-list-item-checkbox").first.is_disabled())
        finally:
            ctx.close()

    def test_popover_keyboard_shift_enter_and_escape(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "Some paragraph text here.\n")
            guest_frame = page.frames[1]
            guest_frame.evaluate(
                """() => {
                  const node = document.querySelector('#content p').firstChild;
                  const range = document.createRange();
                  range.setStart(node, 5);
                  range.setEnd(node, 14);
                  const sel = window.getSelection();
                  sel.removeAllRanges();
                  sel.addRange(range);
                }"""
            )
            popover = frame.locator(".comment-popover")
            popover.wait_for(state="visible", timeout=3000)
            frame.locator(".cp-trigger").click()
            textarea = frame.locator(".cp-input")
            textarea.wait_for(state="visible", timeout=2000)
            textarea.type("Line 1")
            textarea.press("Shift+Enter")
            textarea.type("Line 2")
            self.assertTrue(popover.is_visible())
            self.assertIn("\n", textarea.input_value())

            page.evaluate("() => { window.__messages = []; }")
            textarea.press("Escape")
            popover.wait_for(state="hidden", timeout=2000)
            msgs = page.evaluate("() => window.__messages")
            self.assertFalse(any(m.get("type") == "commentInsert" for m in msgs))
        finally:
            ctx.close()

    def test_script_xss_sanitization_and_unsafe_links(self) -> None:
        ctx, page, frame, external_requests = self._open_guest()
        try:
            xss_md = (
                "<script>window.__xss = 1;</script>\n\n"
                "<img src=\"https://evil.example/leak.png\" onerror=\"window.__xss = 2\">\n\n"
                "<svg onload=\"window.__xss = 3\"><circle /></svg>\n\n"
                "<iframe src=\"https://evil.example/frame\"></iframe>\n\n"
                "[Click JS](javascript:alert(1)) and <a href=\"javascript:alert(2)\">rawJS</a>\n\n"
                "<math href=\"javascript:window.__xss=27\"><mi>x</mi></math>\n\n"
                "<span class=\"katex\"><svg onload=\"window.__xss=28\"><foreignObject><script>window.__xss=29</script></foreignObject><a href=\"javascript:alert(3)\">bad</a></svg></span>\n\n"
                "<input type=\"checkbox\" class=\"task-list-item-checkbox\" data-task=\"fake:99\">\n"
            )
            self._render_doc(page, xss_md)
            guest_frame = page.frames[1]
            self.assertIsNone(guest_frame.evaluate("() => window.__xss"))
            self.assertEqual(frame.locator("#content script, #content iframe, #content foreignObject").count(), 0)
            # Only .katex may contain svg, and no non-a element may carry href; no non-img element may carry src
            self.assertEqual(frame.locator("#content :not(.katex) > svg").count(), 0)
            self.assertEqual(frame.locator("#content :not(a)[href]").count(), 0)
            self.assertEqual(frame.locator("#content :not(img)[src]").count(), 0)
            self.assertEqual(frame.locator("#content input.task-list-item-checkbox").count(), 0)
            self.assertEqual(frame.locator("#content a[href^='javascript:']").count(), 0)

            # MathML-only attributes must not survive on HTML elements
            self._render_doc(page, '<div id="html-mathml-attr" mathcolor="red" notation="box" stretchy="true">hi</div>\n')
            html_attrs = guest_frame.evaluate(
                """() => {
                  const el = document.getElementById('html-mathml-attr');
                  return el ? [...el.attributes].map(a => a.name) : [];
                }"""
            )
            self.assertNotIn("mathcolor", html_attrs)
            self.assertNotIn("notation", html_attrs)
            self.assertNotIn("stretchy", html_attrs)

            # Verify CSP blocks injected inline event handlers even if inserted directly into DOM
            guest_frame.evaluate(
                """() => {
                  document.body.insertAdjacentHTML('beforeend', '<img src="x" onerror="window.__inline=1">');
                }"""
            )
            page.wait_for_timeout(150)
            self.assertIsNone(guest_frame.evaluate("() => window.__inline"))
            self.assertEqual(external_requests, [])
        finally:
            ctx.close()

    def test_katex_svg_and_frac_line_match_reference(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            exprs = [
                r"\sqrt{x^2+1}",
                r"\frac{a}{b}",
                r"\overrightarrow{AB}",
                r"\widehat{abc}",
                r"\sqrt[3]{c}",
            ]
            md = "\n\n".join(f"$$\n{e}\n$$" for e in exprs) + "\n"
            self._render_doc(page, md)
            guest_frame = page.frames[1]

            # Compare live KaTeX svg counts and .frac-line border-bottom-width against imarkKatex.renderToString
            comparison = guest_frame.evaluate(
                """(exprs) => {
                  const refHost = document.createElement('div');
                  refHost.style.position = 'fixed';
                  refHost.style.visibility = 'hidden';
                  refHost.innerHTML = exprs.map(e => window.imarkKatex.renderToString(e, { displayMode: true })).join('');
                  document.body.appendChild(refHost);

                  const liveSvgs = document.querySelectorAll('#content .katex svg').length;
                  const refSvgs = refHost.querySelectorAll('.katex svg').length;

                  const liveFrac = document.querySelector('#content .frac-line');
                  const refFrac = refHost.querySelector('.frac-line');
                  const liveBorder = liveFrac ? getComputedStyle(liveFrac).borderBottomWidth : null;
                  const refBorder = refFrac ? getComputedStyle(refFrac).borderBottomWidth : null;

                  refHost.remove();
                  return { liveSvgs, refSvgs, liveBorder, refBorder };
                }""",
                exprs,
            )
            self.assertGreater(comparison["refSvgs"], 0)
            self.assertEqual(comparison["liveSvgs"], comparison["refSvgs"])
            self.assertIsNotNone(comparison["liveBorder"])
            self.assertEqual(comparison["liveBorder"], comparison["refBorder"])
        finally:
            ctx.close()

    def test_mouse_drag_preserves_selection_copy_and_composer_text(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "Drag across these exact words to test copy.\n")
            guest_frame = page.frames[1]
            p_box = frame.locator("#content p").first.bounding_box()
            assert p_box is not None

            # Real mouse drag across the paragraph
            page.mouse.move(p_box["x"] + 8, p_box["y"] + p_box["height"] / 2)
            page.mouse.down()
            page.mouse.move(p_box["x"] + p_box["width"] - 8, p_box["y"] + p_box["height"] / 2, steps=10)
            page.mouse.up()

            # Wait 500ms past the selectionchange debounce
            page.wait_for_timeout(500)
            frame.locator(".cp-trigger").wait_for(state="visible", timeout=2000)

            sel_state = guest_frame.evaluate(
                """() => {
                  const sel = window.getSelection()?.toString() ?? '';
                  const activeIsInput = document.activeElement?.classList?.contains('cp-input') ?? false;
                  let copied = '';
                  const onCopy = (e) => {
                    copied = window.getSelection()?.toString() ?? '';
                    e.preventDefault();
                  };
                  document.addEventListener('copy', onCopy, { once: true });
                  document.execCommand('copy');
                  return { sel, activeIsInput, copied };
                }"""
            )
            self.assertGreater(len(sel_state["sel"].strip()), 10)
            self.assertFalse(sel_state["activeIsInput"])
            self.assertEqual(sel_state["copied"], sel_state["sel"])

            # Clicking Comment focuses .cp-input
            frame.locator(".cp-trigger").click()
            textarea = frame.locator(".cp-input")
            textarea.wait_for(state="visible", timeout=2000)
            self.assertTrue(
                guest_frame.evaluate("() => document.activeElement?.classList?.contains('cp-input') ?? false")
            )

            # Typing text and clicking the document keeps the composer and its text intact
            textarea.fill("Keep this draft")
            page.mouse.click(p_box["x"] + 2, p_box["y"] + 2)
            page.wait_for_timeout(250)
            self.assertTrue(textarea.is_visible())
            self.assertEqual(textarea.input_value(), "Keep this draft")

            # Pressing Enter submits the preserved draft
            page.evaluate("() => { window.__messages = []; }")
            textarea.focus()
            textarea.press("Enter")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentInsert")
            self.assertEqual(msg["body"], "Keep this draft")
        finally:
            ctx.close()

    def test_links_and_local_images(self) -> None:
        ctx, page, frame, external_requests = self._open_guest()
        try:
            md = (
                "![ok](img/pic.png)\n\n"
                "![remote](https://evil.example/a.png)\n\n"
                '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=" alt="svg" />\n\n'
                "[Ext](https://example.com/docs)\n\n"
                "[Local](other.md#heading)\n\n"
                "[[WikiPage]]\n"
            )
            self._render_doc(page, md, localImages={"img/pic.png": TINY_PNG_B64})

            imgs = frame.locator("#content img")
            self.assertEqual(imgs.nth(0).get_attribute("src"), TINY_PNG_B64)
            self.assertIsNone(imgs.nth(1).get_attribute("src"))
            self.assertEqual(imgs.nth(1).get_attribute("data-blocked-image"), "true")
            self.assertIsNone(imgs.nth(2).get_attribute("src"))
            self.assertEqual(imgs.nth(2).get_attribute("data-blocked-image"), "true")
            self.assertEqual(external_requests, [])

            page.evaluate("() => { window.__messages = []; }")
            frame.locator("#content a", has_text="Ext").click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'openExternal')")
            ext_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "openExternal")
            self.assertEqual(ext_msg["url"], "https://example.com/docs")

            page.evaluate("() => { window.__messages = []; }")
            frame.locator("#content a", has_text="Local").click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'openLocal')")
            loc_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "openLocal")
            self.assertEqual(loc_msg["path"], "/docs/other.md")
            self.assertEqual(loc_msg["anchor"], "heading")

            page.evaluate("() => { window.__messages = []; }")
            frame.locator("#content a", has_text="WikiPage").click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'openWiki')")
            wiki_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "openWiki")
            self.assertEqual(wiki_msg["target"], "WikiPage")
        finally:
            ctx.close()

    def test_existing_note_edit_and_delete(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            md = (
                "Target sentence here.\n\n"
                '<!-- imark quote="Target sentence" by="reviewer" at="2026-11-26T12:00:00Z" color="amber"\n'
                "Old note\n"
                "-->\n"
            )
            self._render_doc(page, md)
            frame.locator(".note-dot").first.click()
            frame.locator(".note-edit").first.click()

            popover = frame.locator(".comment-popover")
            popover.wait_for(state="visible", timeout=3000)
            self.assertEqual(frame.locator(".cp-input").input_value(), "Old note")
            frame.locator(".cp-color[data-color='red']").click()
            frame.locator(".cp-input").fill("Updated note")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator(".cp-input").press("Enter")

            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentUpdate')")
            upd = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentUpdate")
            self.assertEqual(upd["start"], 2)
            self.assertEqual(upd["end"], 4)
            self.assertEqual(upd["body"], "Updated note")
            self.assertEqual(upd["color"], "red")

            frame.locator(".note-dot").first.click()
            page.evaluate("() => { window.__messages = []; }")
            frame.locator(".note-delete").first.click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentRemove')")
            rem = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "commentRemove")
            self.assertEqual(rem["start"], 2)
            self.assertEqual(rem["end"], 4)
        finally:
            ctx.close()

    def test_revision_echo_and_composer_transitions_across_shifted_rerender(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            doc_a = "First para here.\n\nSecond para target words.\n\n- [ ] Task one\n"
            doc_b = "Inserted 1.\n\nInserted 2.\n\n" + doc_a

            self._render_doc(page, doc_a, revision="rev-A")

            # Task toggle echoes current render revision
            page.evaluate("() => { window.__messages = []; }")
            frame.locator("input.task-list-item-checkbox").first.click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'task')")
            task_msg = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "task")
            self.assertEqual(task_msg["revision"], "rev-A")

            # Select in Second para, click Comment, type draft -> observe composer transitions
            guest_frame = page.frames[1]
            page.evaluate("() => { window.__messages = []; }")
            guest_frame.evaluate(
                """() => {
                  const p = document.querySelectorAll('#content p')[1];
                  const node = p.firstChild;
                  const range = document.createRange();
                  range.setStart(node, 0);
                  range.setEnd(node, 11);
                  const sel = window.getSelection();
                  sel.removeAllRanges();
                  sel.addRange(range);
                }"""
            )
            frame.locator(".cp-trigger").wait_for(state="visible", timeout=3000)
            frame.locator(".cp-trigger").click()
            textarea = frame.locator(".cp-input")
            textarea.wait_for(state="visible", timeout=2000)
            textarea.type("Draft on rev A")

            # Re-render shifted doc B with rev-B while dirty draft is open (without clearing __messages)
            page.evaluate(
                "(msg) => window.__sendToGuest(msg)",
                {"type": "render", "markdown": doc_b, "path": "/docs/test.md", "revision": "rev-B"},
            )
            page.wait_for_function("() => window.__messages.some(m => m.type === 'rendered')")
            self.assertTrue(textarea.is_visible())
            self.assertEqual(textarea.input_value(), "Draft on rev A")

            # Submit carries old captured revision rev-A
            textarea.focus()
            textarea.press("Enter")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'commentInsert')")
            msgs = page.evaluate("() => window.__messages")
            insert_msg = next(m for m in msgs if m["type"] == "commentInsert")
            self.assertEqual(insert_msg["revision"], "rev-A")
            self.assertEqual(insert_msg["body"], "Draft on rev A")

            composer_msgs = [(m["open"], m["dirty"]) for m in msgs if m["type"] == "composer"]
            self.assertEqual(composer_msgs, [(True, False), (True, True), (False, False)])

            # Render without revision -> task echoes revision: null
            self._render_doc(page, "- [ ] No rev task\n")
            page.evaluate("() => { window.__messages = []; }")
            frame.locator("input.task-list-item-checkbox").first.click()
            page.wait_for_function("() => window.__messages.some(m => m.type === 'task')")
            no_rev_task = next(m for m in page.evaluate("() => window.__messages") if m["type"] == "task")
            self.assertIsNone(no_rev_task["revision"])
        finally:
            ctx.close()

    def test_action_row_escape_from_document_keeps_selection(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            self._render_doc(page, "Drag across these words to test action row Escape.\n")
            guest_frame = page.frames[1]
            p_box = frame.locator("#content p").first.bounding_box()
            assert p_box is not None

            page.mouse.move(p_box["x"] + 8, p_box["y"] + p_box["height"] / 2)
            page.mouse.down()
            page.mouse.move(p_box["x"] + p_box["width"] - 8, p_box["y"] + p_box["height"] / 2, steps=10)
            page.mouse.up()

            frame.locator(".cp-trigger").wait_for(state="visible", timeout=3000)
            before = guest_frame.evaluate(
                "() => ({ sel: window.getSelection()?.toString() ?? '', tag: document.activeElement?.tagName })"
            )
            self.assertEqual(before["tag"], "BODY")
            self.assertGreater(len(before["sel"].strip()), 5)

            page.keyboard.press("Escape")
            frame.locator(".comment-popover").wait_for(state="hidden", timeout=2000)
            after_sel = guest_frame.evaluate("() => window.getSelection()?.toString() ?? ''")
            self.assertEqual(after_sel, before["sel"])
        finally:
            ctx.close()

    def test_dirty_composer_ignores_plus_and_edit_and_focuses_input(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            md = (
                "First paragraph here.\n\n"
                "Second paragraph here.\n\n"
                '<!-- imark quote="Second paragraph" by="reviewer" at="2026-11-26T12:00:00Z" color="standard"\n'
                "Existing note\n"
                "-->\n\n"
                + ("Spacer line.\n\n" * 8)
                + "Third paragraph here.\n"
            )
            self._render_doc(page, md, revision="rev-1")
            guest_frame = page.frames[1]

            # Open composer on First paragraph via margin +
            first_box = frame.locator("#content p").nth(0).bounding_box()
            assert first_box is not None
            page.mouse.move(first_box["x"] + 20, first_box["y"] + first_box["height"] / 2)
            plus_btn = frame.locator(".block-plus")
            plus_btn.wait_for(state="visible", timeout=3000)
            plus_btn.click()

            textarea = frame.locator(".cp-input")
            textarea.wait_for(state="visible", timeout=2000)
            textarea.fill("draft A")
            quote_before = frame.locator(".cp-quote").inner_text()

            # Blur input, then hover Third paragraph (unobscured by popover) and click margin +
            guest_frame.evaluate("() => { document.activeElement?.blur(); }")
            third_box = frame.locator("#content p", has_text="Third paragraph here.").bounding_box()
            assert third_box is not None
            page.mouse.move(third_box["x"] + 20, third_box["y"] + third_box["height"] / 2)
            plus_btn.wait_for(state="visible", timeout=3000)
            plus_btn.click()

            self.assertEqual(textarea.input_value(), "draft A")
            self.assertEqual(frame.locator(".cp-quote").inner_text(), quote_before)
            self.assertTrue(
                guest_frame.evaluate("() => document.activeElement?.classList?.contains('cp-input') ?? false")
            )

            # Also verify note Edit does not discard dirty draft
            guest_frame.evaluate("() => { document.activeElement?.blur(); }")
            frame.locator(".note-dot").first.click()
            frame.locator(".note-edit").first.click()
            self.assertEqual(textarea.input_value(), "draft A")
            self.assertEqual(frame.locator(".cp-quote").inner_text(), quote_before)
            self.assertTrue(
                guest_frame.evaluate("() => document.activeElement?.classList?.contains('cp-input') ?? false")
            )
        finally:
            ctx.close()

    def test_katex_mathml_matches_reference_corpus(self) -> None:
        ctx, page, frame, _ = self._open_guest()
        try:
            tex = [
                r"\sqrt{x^2+1}", r"\frac{a}{b}", r"\overrightarrow{AB}", r"\widehat{abc}", r"\sqrt[3]{c}",
                r"\cancel{x}", r"\sout{abc}", r"\xrightarrow[under]{over}", r"\overbrace{a+b}^{n}", r"\underbrace{a+b}_{n}",
                r"\boxed{x}", r"\rule{1em}{2pt}", r"\colorbox{yellow}{c}", r"\textcolor{red}{r}", r"\widetilde{xyz}",
                r"\vec{v}", r"\overleftrightarrow{AB}", r"\not= \neq", r"\left(\frac{1}{2}\right)",
                r"\begin{pmatrix}1&2\\3&4\end{pmatrix}",
                r"\bcancel{y}", r"\xcancel{z}", r"\fbox{f}", r"\phantom{x}y", r"\mathbb{R}",
            ]
            md = "\n\n".join(f"$$\n{t}\n$$" for t in tex) + "\n"
            self._render_doc(page, md)
            guest_frame = page.frames[1]

            result = guest_frame.evaluate(
                """(tex) => {
                  const k = globalThis.imarkKatex;
                  const live = [...document.querySelectorAll('#content .katex-display')];
                  const lostTags = {};
                  const lostAttrs = {};
                  for (let i = 0; i < tex.length; i++) {
                    const ref = document.createElement('div');
                    ref.innerHTML = k.renderToString(tex[i], { displayMode: true, throwOnError: false });
                    const lm = live[i]?.querySelector('math');
                    const rm = ref.querySelector('math');
                    if (!lm || !rm) return { error: 'missing math', index: i };
                    const lTags = [...lm.querySelectorAll('*')].map(e => e.localName);
                    const rTags = [...rm.querySelectorAll('*')].map(e => e.localName);
                    if (lTags.length !== rTags.length) {
                      for (const t of rTags) {
                        if (!lTags.includes(t)) lostTags[t] = (lostTags[t] || 0) + 1;
                      }
                    }
                    const lEls = [lm, ...lm.querySelectorAll('*')];
                    const rEls = [rm, ...rm.querySelectorAll('*')];
                    for (let j = 0; j < Math.min(lEls.length, rEls.length); j++) {
                      for (const a of rEls[j].attributes) {
                        if (lEls[j].getAttribute(a.name) !== a.value) {
                          lostAttrs[a.name] = (lostAttrs[a.name] || 0) + 1;
                        }
                      }
                    }
                  }
                  return { lostTags, lostAttrs };
                }""",
                tex,
            )
            self.assertNotIn("error", result)
            self.assertEqual(result["lostTags"], {})
            self.assertEqual(result["lostAttrs"], {})
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
