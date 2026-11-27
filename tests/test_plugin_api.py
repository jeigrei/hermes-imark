"""Tests for dashboard/manifest.json and dashboard/plugin_api.py."""

from __future__ import annotations

import base64
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import types
from typing import Any
import unicodedata
import unittest
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError as exc:
    raise unittest.SkipTest(f"fastapi not available: {exc}")

REPO_ROOT = Path(__file__).resolve().parents[1]

_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen
_GUARD_PATCHES: list[Any] = []


def _guarded_subprocess_call(orig: Any, fn_name: str) -> Any:
    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        cmd = args[0] if args else kwargs.get("args")
        head = ""
        if isinstance(cmd, (list, tuple)) and cmd:
            head = os.path.basename(str(cmd[0]))
        elif isinstance(cmd, str):
            head = os.path.basename(cmd.split()[0]) if cmd.strip() else ""
        if head in {"open", "osascript"}:
            raise AssertionError(f"Unmocked {fn_name} invocation of {cmd!r} in headless test")
        return orig(*args, **kwargs)

    return _wrapper


def setUpModule() -> None:
    p_run = patch(
        "subprocess.run",
        side_effect=_guarded_subprocess_call(_ORIG_SUBPROCESS_RUN, "subprocess.run"),
    )
    p_popen = patch(
        "subprocess.Popen",
        side_effect=_guarded_subprocess_call(_ORIG_SUBPROCESS_POPEN, "subprocess.Popen"),
    )
    p_run.start()
    p_popen.start()
    _GUARD_PATCHES.extend([p_run, p_popen])


def tearDownModule() -> None:
    while _GUARD_PATCHES:
        _GUARD_PATCHES.pop().stop()


def _make_mock_file_safety(
    blocked_reads: set[str] | None = None,
    denied_writes: set[str] | None = None,
) -> types.ModuleType:
    blocked_reads = set() if blocked_reads is None else blocked_reads
    denied_writes = set() if denied_writes is None else denied_writes
    mod = types.ModuleType("agent.file_safety")

    def _is_protected(path: str) -> bool:
        norm = path.replace("\\", "/")
        base = os.path.basename(norm)
        return (
            path in blocked_reads
            or base == ".env"
            or "/.ssh/" in norm
            or norm.endswith("/.ssh")
            or path.startswith("\\\\?\\UNC\\")
            or path.startswith("\\??\\")
        )

    def get_read_block_error(path: str) -> str | None:
        if _is_protected(path):
            return f"Access denied: {path} is protected"
        return None

    def get_write_denied_error(path: str, *, verb: str = "Write", entry: bool = False) -> str | None:
        if path in denied_writes or _is_protected(path):
            return f"{verb} denied: {path} is protected"
        return None

    mod.get_read_block_error = get_read_block_error  # type: ignore[attr-defined]
    mod.get_write_denied_error = get_write_denied_error  # type: ignore[attr-defined]
    return mod


def _make_mock_plugin_storage(hermes_home: Path) -> types.ModuleType:
    mod = types.ModuleType("plugins.plugin_storage")

    def plugin_data_dir(name: str) -> Path:
        root = hermes_home / "plugin-data" / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    mod.plugin_data_dir = plugin_data_dir  # type: ignore[attr-defined]
    return mod


def _load_api_like_hermes(module_name: str = "hermes_dashboard_plugin_imark") -> types.ModuleType:
    api_path = REPO_ROOT / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location(module_name, api_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


class PluginApiTests(unittest.TestCase):
    def setUp(self) -> None:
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
        self.mock_fs = _make_mock_file_safety(self.blocked_reads, self.denied_writes)
        self.mock_storage = _make_mock_plugin_storage(self.hermes_home)

        agent_pkg = types.ModuleType("agent")
        agent_pkg.file_safety = self.mock_fs  # type: ignore[attr-defined]
        plugins_pkg = types.ModuleType("plugins")
        plugins_pkg.plugin_storage = self.mock_storage  # type: ignore[attr-defined]

        self.mod_patcher = patch.dict(
            sys.modules,
            {
                "agent": agent_pkg,
                "agent.file_safety": self.mock_fs,
                "plugins": plugins_pkg,
                "plugins.plugin_storage": self.mock_storage,
            },
        )
        self.mod_patcher.start()

        self.api_mod = _load_api_like_hermes()
        self.api_mod._comments_mod._UNDO_STACKS.clear()

        app = FastAPI()
        app.include_router(self.api_mod.router, prefix="/api/plugins/imark")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if hasattr(self.api_mod, "stop_review_watcher"):
            self.api_mod.stop_review_watcher()
        self.api_mod._comments_mod._UNDO_STACKS.clear()
        sys.modules.pop("hermes_dashboard_plugin_imark", None)
        self.mod_patcher.stop()
        self.env_patcher.stop()
        self.tmp_ctx.cleanup()

    def _write_doc(self, rel: str, content: str) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def _post_bounded(self, endpoint: str, payload: dict[str, Any], fifo_path: Path, timeout: float = 5.0) -> Any:
        result_box: list[Any] = []
        error_box: list[BaseException] = []

        def _do_post() -> None:
            try:
                result_box.append(self.client.post(f"/api/plugins/imark{endpoint}", json=payload))
            except BaseException as exc:  # pragma: no cover
                error_box.append(exc)

        worker = threading.Thread(target=_do_post, daemon=True)
        worker.start()
        worker.join(timeout=timeout)
        if worker.is_alive():
            try:
                fd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
            worker.join(timeout=2.0)
            self.fail(f"POST {endpoint} hung on FIFO path {fifo_path.name}")
        if error_box:
            raise error_box[0]
        return result_box[0]

    def test_manifest_and_isolation_imports(self) -> None:
        manifest = json.loads((REPO_ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {"name": "imark", "api": "plugin_api.py"})
        self.assertTrue(self.api_mod._safety_mod.__name__.startswith("_hermes_imark_plugin_"))
        self.assertTrue(self.api_mod._tools_mod.__name__.startswith("_hermes_imark_plugin_"))

    def test_health_and_unrelated_404(self) -> None:
        with (
            patch.object(self.api_mod._tools_mod, "_is_imark_app_installed", return_value=True),
            patch.object(self.api_mod.sys, "platform", "darwin"),
        ):
            r = self.client.get("/api/plugins/imark/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True, "platform": "darwin", "appAvailable": True})

        with (
            patch.object(self.api_mod._tools_mod, "_is_imark_app_installed", return_value=False),
            patch.object(self.api_mod.sys, "platform", "darwin"),
        ):
            r = self.client.get("/api/plugins/imark/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True, "platform": "darwin", "appAvailable": False})

        fake_route = self.client.post("/api/plugins/imark/unrelated/route", json={})
        self.assertEqual(fake_route.status_code, 404)

    def test_renderer_shell_absent_and_present(self) -> None:
        absent_primary = self.tmp / "absent-dashboard" / "renderer-shell.html"
        absent_fallback = self.tmp / "absent-renderer" / "shell.html"
        with patch.object(
            self.api_mod,
            "_RENDERER_SHELL_CANDIDATES",
            (absent_primary, absent_fallback),
        ):
            shell_404 = self.client.get("/api/plugins/imark/renderer-shell")
            self.assertEqual(shell_404.status_code, 404)
            self.assertEqual(
                shell_404.json(),
                {
                    "ok": False,
                    "error": "renderer_not_shipped",
                    "message": "Imark renderer shell is not shipped yet.",
                },
            )

        expected_html = "<!doctype html><html><body><div id='imark'>ok</div></body></html>\n"
        present_fallback = self.tmp / "present-renderer" / "shell.html"
        present_fallback.parent.mkdir(parents=True, exist_ok=True)
        present_fallback.write_text(expected_html, encoding="utf-8")

        with patch.object(
            self.api_mod,
            "_RENDERER_SHELL_CANDIDATES",
            (absent_primary, present_fallback),
        ):
            shell_200 = self.client.get("/api/plugins/imark/renderer-shell")
            self.assertEqual(shell_200.status_code, 200)
            self.assertEqual(shell_200.json(), {"html": expected_html})

    def test_doc_read_notes_active_review_and_errors(self) -> None:
        doc = self._write_doc(
            "plan.md",
            '# Plan\n\nHello world.\n\n<!-- imark quote="Hello" by="alice" at="2026-11-26T00:00:00Z"\nCheck this\n-->\n',
        )
        req = self.api_mod._handshake_mod.request_review(path=[str(doc)], by="alice")

        r = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["content"], doc.read_text(encoding="utf-8"))
        self.assertIn("size", body["stamp"])
        self.assertIn("mtime_ns", body["stamp"])
        self.assertEqual(len(body["notes"]), 1)
        self.assertEqual(body["notes"][0]["quote"], "Hello")
        self.assertEqual(body["activeReview"]["nonce"], req.nonce)
        self.assertEqual(body["activeReview"]["status"], "pending")
        self.assertEqual(body["localImages"], {})

        # 400 invalid empty path
        self.assertEqual(self.client.post("/api/plugins/imark/doc/read", json={"path": "  "}).status_code, 400)
        # 404 missing .md
        self.assertEqual(
            self.client.post("/api/plugins/imark/doc/read", json={"path": str(self.tmp / "missing.md")}).status_code,
            404,
        )
        # 403 safety (non-md, .env, .ssh, symlink)
        txt = self._write_doc("notes.txt", "secret")
        self.assertEqual(self.client.post("/api/plugins/imark/doc/read", json={"path": str(txt)}).status_code, 403)
        ssh_md = self._write_doc(".ssh/id_rsa.md", "# secret")
        r_ssh = self.client.post("/api/plugins/imark/doc/read", json={"path": str(ssh_md)})
        self.assertEqual(r_ssh.status_code, 403)
        self.assertNotIn(".ssh", r_ssh.text)

    def test_doc_read_local_images_safety_and_caps(self) -> None:
        img_dir = self.tmp / "docs" / "images"
        img_dir.mkdir(parents=True)
        valid_png = img_dir / "diagram.png"
        valid_png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

        svg_file = img_dir / "icon.svg"
        svg_file.write_text('<svg onload="alert(1)"></svg>', encoding="utf-8")

        disguised_svg = img_dir / "sneaky.png"
        disguised_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>', encoding="utf-8")

        oversized = img_dir / "huge.png"
        oversized.write_bytes(b"\x89PNG" + b"a" * (5 * 1024 * 1024 + 10))

        # Symlink to protected .ssh image and symlink to .txt
        ssh_dir = self.tmp / ".ssh"
        ssh_dir.mkdir(parents=True)
        (ssh_dir / "secret.png").write_bytes(b"\x89PNGsecret")
        (img_dir / "sym_secret.png").symlink_to(ssh_dir / "secret.png")

        secret_txt = self.tmp / "secret.txt"
        secret_txt.write_text("nope", encoding="utf-8")
        (img_dir / "sym_txt.png").symlink_to(secret_txt)

        # Traversal to protected .env
        env_img = self.tmp / ".env"
        env_img.write_text("KEY=1", encoding="utf-8")

        doc = self._write_doc(
            "docs/readme.md",
            "\n".join(
                [
                    "![ok](images/diagram.png)",
                    "![remote](https://example.com/a.png)",
                    "![svg](images/icon.svg)",
                    "![disguised](images/sneaky.png)",
                    "![huge](images/huge.png)",
                    "![sym1](images/sym_secret.png)",
                    "![sym2](images/sym_txt.png)",
                    "![trav](../.ssh/secret.png)",
                    "![env](../.env)",
                ]
            ),
        )

        r = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)})
        self.assertEqual(r.status_code, 200)
        imgs = r.json()["localImages"]
        self.assertEqual(list(imgs.keys()), ["images/diagram.png"])
        expected_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        self.assertEqual(imgs["images/diagram.png"], f"data:image/png;base64,{expected_b64}")

    def test_doc_read_local_images_20mb_total_cap(self) -> None:
        img_dir = self.tmp / "cap" / "img"
        img_dir.mkdir(parents=True)
        chunk = b"\x89PNG\r\n\x1a\n" + b"x" * (4 * 1024 * 1024)  # ~4MB each -> 5 fit (20MB), 6th exceeds
        refs = []
        for idx in range(6):
            p = img_dir / f"p{idx}.png"
            p.write_bytes(chunk)
            refs.append(f"![p{idx}](img/p{idx}.png)")
        doc = self._write_doc("cap/doc.md", "\n".join(refs))

        r = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)})
        self.assertEqual(r.status_code, 200)
        imgs = r.json()["localImages"]
        self.assertEqual(len(imgs), 4)

    def test_all_mutations_guards_stale_and_undo_conflicts(self) -> None:
        doc = self._write_doc("work.md", "# Title\n\nAlpha beta.\n\n- [ ] Task one\n")

        # Read initial stamp
        read_res = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()
        stamp = read_res["stamp"]

        # Undo before any mutation -> 409 conflict
        r_undo_empty = self.client.post("/api/plugins/imark/doc/undo", json={"path": str(doc), "stamp": stamp})
        self.assertEqual(r_undo_empty.status_code, 409)

        # Insert comment (0-based afterLine)
        r_ins = self.client.post(
            "/api/plugins/imark/comment/insert",
            json={
                "path": str(doc),
                "quote": "Alpha",
                "body": "First note",
                "color": "amber",
                "afterLine": 2,
                "occurrence": 1,
                "author": "reviewer",
                "scope": "block",
                "stamp": stamp,
            },
        )
        self.assertEqual(r_ins.status_code, 200)
        stamp = r_ins.json()["stamp"]

        # Stale stamp on insert -> 409
        r_ins_stale = self.client.post(
            "/api/plugins/imark/comment/insert",
            json={"path": str(doc), "quote": "Alpha", "body": "Stale", "afterLine": 2, "stamp": read_res["stamp"]},
        )
        self.assertEqual(r_ins_stale.status_code, 409)

        # Read notes to get 1-based parse_notes line and find 0-based start..end
        read2 = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()
        self.assertEqual(len(read2["notes"]), 1)
        one_based_line = read2["notes"][0]["line"]
        start_zero = one_based_line - 1
        end_zero = start_zero + 2

        # Update comment (0-based start/end)
        r_upd = self.client.post(
            "/api/plugins/imark/comment/update",
            json={"path": str(doc), "start": start_zero, "end": end_zero, "body": "Edited note", "color": "blue", "stamp": stamp},
        )
        self.assertEqual(r_upd.status_code, 200)
        self.assertTrue(r_upd.json()["updated"])
        stamp = r_upd.json()["stamp"]

        # Resolve comment (1-based lines!)
        r_res_bad = self.client.post(
            "/api/plugins/imark/comment/resolve",
            json={"path": str(doc), "lines": [0], "stamp": stamp},
        )
        self.assertEqual(r_res_bad.status_code, 400)

        r_res = self.client.post(
            "/api/plugins/imark/comment/resolve",
            json={"path": str(doc), "lines": [one_based_line], "date": "2026-11-26", "stamp": stamp},
        )
        self.assertEqual(r_res.status_code, 200)
        self.assertEqual(r_res.json()["resolvedCount"], 1)
        self.assertEqual(r_res.json()["resolvedLines"], [one_based_line])
        stamp = r_res.json()["stamp"]

        # Remove comment (0-based start/end)
        r_rem = self.client.post(
            "/api/plugins/imark/comment/remove",
            json={"path": str(doc), "start": start_zero, "end": end_zero, "stamp": stamp},
        )
        self.assertEqual(r_rem.status_code, 200)
        self.assertTrue(r_rem.json()["removed"])
        stamp = r_rem.json()["stamp"]

        # Task toggle (0-based line 4)
        r_task = self.client.post(
            "/api/plugins/imark/task/toggle",
            json={"path": str(doc), "line": 4, "checked": True, "stamp": stamp},
        )
        self.assertEqual(r_task.status_code, 200)
        self.assertTrue(r_task.json()["checked"])
        stamp = r_task.json()["stamp"]

        # Task toggle invalid line -> 400
        self.assertEqual(
            self.client.post("/api/plugins/imark/task/toggle", json={"path": str(doc), "line": 0, "checked": True, "stamp": stamp}).status_code,
            400,
        )

        # Undo restores prior state
        r_undo = self.client.post("/api/plugins/imark/doc/undo", json={"path": str(doc), "stamp": stamp})
        self.assertEqual(r_undo.status_code, 200)
        self.assertTrue(r_undo.json()["restored"])
        stamp = r_undo.json()["stamp"]
        self.assertIn("- [ ] Task one", doc.read_text(encoding="utf-8"))

        # Save document
        r_save = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc), "text": "# Saved\n", "stamp": stamp},
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertEqual(doc.read_text(encoding="utf-8"), "# Saved\n")

        # Stale stamp on save -> 409
        r_save_stale = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc), "text": "# Nope\n", "stamp": stamp},
        )
        self.assertEqual(r_save_stale.status_code, 409)

        # Guarded write rejection on every mutation path
        protected = self._write_doc(".ssh/locked.md", "# Locked\n- [ ] Item\n")
        dummy_stamp = {"size": 1, "mtime_ns": 1}
        for endpoint, payload in [
            ("/doc/save", {"path": str(protected), "text": "x", "stamp": dummy_stamp}),
            ("/comment/insert", {"path": str(protected), "body": "x", "stamp": dummy_stamp}),
            ("/comment/update", {"path": str(protected), "start": 0, "end": 0, "body": "x", "stamp": dummy_stamp}),
            ("/comment/remove", {"path": str(protected), "start": 0, "end": 0, "stamp": dummy_stamp}),
            ("/comment/resolve", {"path": str(protected), "lines": [1], "stamp": dummy_stamp}),
            ("/task/toggle", {"path": str(protected), "line": 1, "checked": True, "stamp": dummy_stamp}),
            ("/doc/undo", {"path": str(protected), "stamp": dummy_stamp}),
        ]:
            res = self.client.post(f"/api/plugins/imark{endpoint}", json=payload)
            self.assertEqual(res.status_code, 403, f"{endpoint} did not return 403")

    def test_app_open_shell_free_and_unavailable_app(self) -> None:
        doc = self._write_doc("open_me.md", "# Open\n")

        with (
            patch.object(self.api_mod._tools_mod, "_is_imark_app_installed", return_value=True),
            patch.object(self.api_mod.sys, "platform", "darwin"),
            patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run,
        ):
            mock_run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
            r = self.client.post("/api/plugins/imark/app/open", json={"path": str(doc)})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True, "opened": True, "target": "app"})
            mock_run.assert_called_once()
            args, kwargs = mock_run.call_args
            self.assertEqual(args[0], ["/usr/bin/open", "-a", "Imark", str(doc.resolve())])
            self.assertFalse(kwargs.get("shell", False))

        with (
            patch.object(self.api_mod._tools_mod, "_is_imark_app_installed", return_value=False),
            patch.object(self.api_mod.sys, "platform", "darwin"),
            patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run,
        ):
            r = self.client.post("/api/plugins/imark/app/open", json={"path": str(doc)})
            self.assertEqual(r.status_code, 404)
            mock_run.assert_not_called()

        with (
            patch.object(self.api_mod.sys, "platform", "linux"),
            patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run,
        ):
            r = self.client.post("/api/plugins/imark/app/open", json={"path": str(doc)})
            self.assertEqual(r.status_code, 400)
            mock_run.assert_not_called()

        # Protected and missing paths never call open
        ssh_doc = self._write_doc(".ssh/secret.md", "# No\n")
        with patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run:
            self.assertEqual(
                self.client.post("/api/plugins/imark/app/open", json={"path": str(ssh_doc)}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post("/api/plugins/imark/app/open", json={"path": str(self.tmp / "none.md")}).status_code,
                404,
            )
            mock_run.assert_not_called()

    def test_package_relative_import_second_scope(self) -> None:
        saved_top = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == "core" or k.startswith("core.") or k == "tools"
        }
        scope_pkg = "hermes_plugins.imark__home_testscope"
        added_hp = False
        if "hermes_plugins" not in sys.modules:
            hp = types.ModuleType("hermes_plugins")
            hp.__path__ = []  # type: ignore[attr-defined]
            sys.modules["hermes_plugins"] = hp
            added_hp = True

        spec = importlib.util.spec_from_file_location(
            scope_pkg,
            REPO_ROOT / "__init__.py",
            submodule_search_locations=[str(REPO_ROOT)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[scope_pkg] = pkg
        try:
            spec.loader.exec_module(pkg)
            scoped_api = importlib.import_module(f"{scope_pkg}.dashboard.plugin_api")
            self.assertFalse(any(k == "core" or k.startswith("core.") for k in sys.modules))
            self.assertNotIn("tools", sys.modules)
            self.assertEqual(scoped_api._safety_mod.__name__, f"{scope_pkg}.core.safety")
            app = FastAPI()
            app.include_router(scoped_api.router, prefix="/api/plugins/imark")
            c = TestClient(app)
            ssh_doc = self._write_doc(".ssh/scoped.md", "# Scoped\n")
            self.assertEqual(c.post("/api/plugins/imark/doc/read", json={"path": str(ssh_doc)}).status_code, 403)
        finally:
            for k in list(sys.modules):
                if k == scope_pkg or k.startswith(f"{scope_pkg}."):
                    sys.modules.pop(k, None)
            if added_hp:
                sys.modules.pop("hermes_plugins", None)
            sys.modules.update(saved_top)

    def test_validation_errors_return_400_without_echoing_body(self) -> None:
        secret_marker = "SECRET_BODY_MARKER_DO_NOT_ECHO"
        dummy_stamp = {"size": 1, "mtime_ns": 1}
        wrong_type_cases: list[tuple[str, dict[str, object]]] = [
            ("/doc/read", {"path": 5}),
            ("/doc/save", {"path": secret_marker, "text": 123, "stamp": dummy_stamp}),
            ("/comment/insert", {"path": secret_marker, "afterLine": "x", "stamp": dummy_stamp}),
            ("/comment/update", {"path": secret_marker, "start": "x", "end": 0, "body": "b", "stamp": dummy_stamp}),
            ("/comment/remove", {"path": secret_marker, "start": 0, "end": "x", "stamp": dummy_stamp}),
            ("/comment/resolve", {"path": secret_marker, "lines": ["x"], "stamp": dummy_stamp}),
            ("/task/toggle", {"path": secret_marker, "line": "x", "checked": True, "stamp": dummy_stamp}),
            ("/doc/undo", {"path": secret_marker, "stamp": {"size": "x", "mtime_ns": 1}}),
            ("/app/open", {"path": 5}),
        ]

        for endpoint, wrong_payload in wrong_type_cases:
            url = f"/api/plugins/imark{endpoint}"
            for kind, res in [
                ("missing", self.client.post(url, json={})),
                ("wrong_type", self.client.post(url, json=wrong_payload)),
                (
                    "malformed_json",
                    self.client.post(
                        url,
                        content=f'{{"path": "{secret_marker}", bad'.encode("utf-8"),
                        headers={"content-type": "application/json"},
                    ),
                ),
            ]:
                self.assertEqual(res.status_code, 400, f"{endpoint} ({kind}) returned {res.status_code}: {res.text}")
                body = res.json()
                self.assertIs(body["ok"], False)
                self.assertEqual(body["error"], "invalid_request")
                self.assertNotIn("input", body)
                self.assertNotIn(secret_marker, res.text)

    def test_stamp_required_and_missing_target_404_on_all_mutations(self) -> None:
        doc = self._write_doc("req_stamp.md", "# Title\n\nBody\n")
        missing = self.tmp / "does_not_exist.md"
        dummy_stamp = {"size": 1, "mtime_ns": 1}

        mutations_without_stamp: list[tuple[str, dict[str, object]]] = [
            ("/doc/save", {"path": str(doc), "text": "# Overwritten\n"}),
            ("/comment/insert", {"path": str(doc), "body": "note"}),
            ("/comment/update", {"path": str(doc), "start": 0, "end": 0, "body": "note"}),
            ("/comment/remove", {"path": str(doc), "start": 0, "end": 0}),
            ("/comment/resolve", {"path": str(doc), "lines": [1]}),
            ("/task/toggle", {"path": str(doc), "line": 0, "checked": True}),
            ("/doc/undo", {"path": str(doc)}),
        ]
        for endpoint, payload in mutations_without_stamp:
            res = self.client.post(f"/api/plugins/imark{endpoint}", json=payload)
            self.assertEqual(res.status_code, 400, f"{endpoint} without stamp returned {res.status_code}")
            self.assertEqual(res.json()["error"], "invalid_request")
        self.assertEqual(doc.read_text(encoding="utf-8"), "# Title\n\nBody\n")

        mutations_missing_target: list[tuple[str, dict[str, object]]] = [
            ("/doc/save", {"path": str(missing), "text": "# Created?\n", "stamp": dummy_stamp}),
            ("/comment/insert", {"path": str(missing), "body": "note", "stamp": dummy_stamp}),
            ("/comment/update", {"path": str(missing), "start": 0, "end": 0, "body": "note", "stamp": dummy_stamp}),
            ("/comment/remove", {"path": str(missing), "start": 0, "end": 0, "stamp": dummy_stamp}),
            ("/comment/resolve", {"path": str(missing), "lines": [1], "stamp": dummy_stamp}),
            ("/task/toggle", {"path": str(missing), "line": 0, "checked": True, "stamp": dummy_stamp}),
            ("/doc/undo", {"path": str(missing), "stamp": dummy_stamp}),
        ]
        for endpoint, payload in mutations_missing_target:
            res = self.client.post(f"/api/plugins/imark{endpoint}", json=payload)
            self.assertEqual(res.status_code, 404, f"{endpoint} missing target returned {res.status_code}")
            self.assertEqual(res.json()["error"], "not_found")
        self.assertFalse(missing.exists())

    def test_undo_rejects_outside_edit_even_with_reread_stamp_and_chains_ui_edits(self) -> None:
        doc = self._write_doc("undo_chain.md", "# Title\n\nAlpha.\n")
        stamp0 = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["stamp"]

        # UI inserts a note
        r_ins = self.client.post(
            "/api/plugins/imark/comment/insert",
            json={"path": str(doc), "quote": "Alpha.", "body": "Note 1", "afterLine": 2, "stamp": stamp0},
        )
        self.assertEqual(r_ins.status_code, 200)

        # Outside agent appends a line
        with open(doc, "a", encoding="utf-8") as fh:
            fh.write("\nOutside agent line\n")

        # UI re-reads and gets the fresh stamp, then calls /doc/undo with it
        fresh_stamp = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["stamp"]
        r_undo_blocked = self.client.post(
            "/api/plugins/imark/doc/undo",
            json={"path": str(doc), "stamp": fresh_stamp},
        )
        self.assertEqual(r_undo_blocked.status_code, 409)
        self.assertEqual(r_undo_blocked.json()["error"], "file_changed")
        self.assertIn("Outside agent line", doc.read_text(encoding="utf-8"))

        # Two UI edits followed by two undos still chain cleanly
        doc2 = self._write_doc("undo_two.md", "# Two\n\nStart.\n")
        s0 = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc2)}).json()["stamp"]
        s1 = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc2), "text": "# Two\n\nEdit 1.\n", "stamp": s0},
        ).json()["stamp"]
        s2 = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc2), "text": "# Two\n\nEdit 2.\n", "stamp": s1},
        ).json()["stamp"]

        u1 = self.client.post("/api/plugins/imark/doc/undo", json={"path": str(doc2), "stamp": s2})
        self.assertEqual(u1.status_code, 200)
        self.assertEqual(doc2.read_text(encoding="utf-8"), "# Two\n\nEdit 1.\n")

        u2 = self.client.post("/api/plugins/imark/doc/undo", json={"path": str(doc2), "stamp": u1.json()["stamp"]})
        self.assertEqual(u2.status_code, 200)
        self.assertEqual(doc2.read_text(encoding="utf-8"), "# Two\n\nStart.\n")

    def test_local_images_magic_bytes_hardlink_and_fifo(self) -> None:
        img_dir = self.tmp / "magic" / "img"
        img_dir.mkdir(parents=True)

        # Valid magic bytes for supported formats
        (img_dir / "ok.jpg").write_bytes(b"\xff\xd8\xff\xe0jpgdata")
        (img_dir / "ok.gif").write_bytes(b"GIF89agifdata")
        (img_dir / "ok.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPvp8")
        (img_dir / "ok.avif").write_bytes(b"\x00\x00\x00\x1cftypavifdata")

        # Spoofed/active content disguised as .png
        (img_dir / "bom.png").write_bytes(b"\xef\xbb\xbf<svg onload='alert(1)'></svg>")
        (img_dir / "cmt.png").write_bytes(b"<!-- x --><svg onload='alert(1)'></svg>")
        (img_dir / "html.png").write_bytes(b"<script>alert(1)</script>")
        (img_dir / "mismatch.png").write_bytes(b"\xff\xd8\xff\xe0actually_jpeg")

        # Hardlink to $HERMES_HOME/auth.json
        auth_json = self.hermes_home / "auth.json"
        auth_json.write_text('{"token":"secret-value"}', encoding="utf-8")
        os.link(auth_json, img_dir / "hard_auth.png")

        # FIFO named pipe.png (must not hang /doc/read)
        fifo_path = img_dir / "pipe.png"
        os.mkfifo(fifo_path)

        doc = self._write_doc(
            "magic/doc.md",
            "\n".join(
                [
                    "![jpg](img/ok.jpg)",
                    "![gif](img/ok.gif)",
                    "![webp](img/ok.webp)",
                    "![avif](img/ok.avif)",
                    "![bom](img/bom.png)",
                    "![cmt](img/cmt.png)",
                    "![html](img/html.png)",
                    "![mismatch](img/mismatch.png)",
                    "![hard](img/hard_auth.png)",
                    "![fifo](img/pipe.png)",
                ]
            ),
        )

        r = self._post_bounded("/doc/read", {"path": str(doc)}, fifo_path)
        self.assertEqual(r.status_code, 200)
        imgs = r.json()["localImages"]
        self.assertEqual(
            set(imgs.keys()),
            {"img/ok.jpg", "img/ok.gif", "img/ok.webp", "img/ok.avif"},
        )
        self.assertTrue(imgs["img/ok.jpg"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(imgs["img/ok.gif"].startswith("data:image/gif;base64,"))
        self.assertTrue(imgs["img/ok.webp"].startswith("data:image/webp;base64,"))
        self.assertTrue(imgs["img/ok.avif"].startswith("data:image/avif;base64,"))

    def test_local_images_with_real_agent_file_safety(self) -> None:
        hermes_repo = Path(os.environ.get("HERMES_AGENT_SOURCE", Path.home() / ".hermes" / "hermes-agent")).expanduser().resolve()
        if not (hermes_repo / "agent" / "file_safety.py").is_file():
            self.skipTest("hermes-agent repo not present")

        hermes_repo_str = str(hermes_repo)
        sys.path.insert(0, hermes_repo_str)

        saved_mods = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == "agent" or k.startswith("agent.") or k == "tools" or k.startswith("tools.")
        }
        try:
            real_fs = importlib.import_module("agent.file_safety")
            self.assertEqual(Path(real_fs.__file__).resolve(), (hermes_repo / "agent" / "file_safety.py").resolve())

            img_dir = self.tmp / "real_fs" / "img"
            img_dir.mkdir(parents=True)
            (img_dir / "valid.png").write_bytes(b"\x89PNG\r\n\x1a\nok")
            (img_dir / "bom.png").write_bytes(b"\xef\xbb\xbf<svg onload='1'>")
            auth_json = self.hermes_home / "auth.json"
            auth_json.write_text('{"api_key":"secret"}', encoding="utf-8")
            os.link(auth_json, img_dir / "hard_auth.png")
            tokens_dir = self.hermes_home / "mcp-tokens"
            tokens_dir.mkdir(parents=True, exist_ok=True)
            guarded_png = tokens_dir / "tok.png"
            guarded_png.write_bytes(b"\x89PNG\r\n\x1a\nTOKEN-IN-GUARDED-DIR")
            os.link(guarded_png, img_dir / "hard_tok.png")
            fifo_path = img_dir / "pipe.png"
            os.mkfifo(fifo_path)

            doc = self._write_doc(
                "real_fs/doc.md",
                "![v](img/valid.png)\n![b](img/bom.png)\n![h](img/hard_auth.png)\n![ht](img/hard_tok.png)\n![p](img/pipe.png)\n",
            )
            r = self._post_bounded("/doc/read", {"path": str(doc)}, fifo_path)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(list(r.json()["localImages"].keys()), ["img/valid.png"])
        finally:
            for k in list(sys.modules):
                if k == "agent" or k.startswith("agent.") or k == "tools" or k.startswith("tools."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_mods)
            if hermes_repo_str in sys.path:
                sys.path.remove(hermes_repo_str)

    def test_concurrent_same_stamp_mutations_do_not_lose_updates(self) -> None:
        # 30 trials of insert+insert with identical stamp
        doc_ins = self._write_doc("race_ins.md", "# Race\n\nAlpha beta.\n")
        ins_200s = 0
        for trial in range(30):
            stamp = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc_ins)}).json()["stamp"]
            barrier = threading.Barrier(2)
            statuses: list[int] = []
            lock = threading.Lock()

            def _run_insert(idx: int) -> None:
                barrier.wait(timeout=5.0)
                res = self.client.post(
                    "/api/plugins/imark/comment/insert",
                    json={
                        "path": str(doc_ins),
                        "quote": "Alpha",
                        "body": f"note-{trial}-{idx}",
                        "afterLine": 2,
                        "stamp": stamp,
                    },
                )
                with lock:
                    statuses.append(res.status_code)

            t1 = threading.Thread(target=_run_insert, args=(0,))
            t2 = threading.Thread(target=_run_insert, args=(1,))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(statuses), [200, 409], f"insert+insert trial {trial}: {statuses}")
            ins_200s += 1

        notes = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc_ins)}).json()["notes"]
        self.assertEqual(len(notes), ins_200s)

        # 30 trials of insert+toggle with identical stamp
        doc_mix = self._write_doc("race_mix.md", "# Race Mix\n\nAlpha beta.\n\n- [ ] Task item\n")
        expected_inserts = 0
        for trial in range(30):
            read_body = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc_mix)}).json()
            stamp = read_body["stamp"]
            lines = read_body["content"].split("\n")
            task_line = next(i for i, line in enumerate(lines) if "Task item" in line)
            target_checked = "[ ]" in lines[task_line]
            barrier = threading.Barrier(2)
            outcomes: dict[str, int] = {}
            lock = threading.Lock()

            def _do_insert() -> None:
                barrier.wait(timeout=5.0)
                res = self.client.post(
                    "/api/plugins/imark/comment/insert",
                    json={
                        "path": str(doc_mix),
                        "quote": "Alpha",
                        "body": f"mix-{trial}",
                        "afterLine": 2,
                        "stamp": stamp,
                    },
                )
                with lock:
                    outcomes["insert"] = res.status_code

            def _do_toggle() -> None:
                barrier.wait(timeout=5.0)
                res = self.client.post(
                    "/api/plugins/imark/task/toggle",
                    json={
                        "path": str(doc_mix),
                        "line": task_line,
                        "checked": target_checked,
                        "stamp": stamp,
                    },
                )
                with lock:
                    outcomes["toggle"] = res.status_code

            t1 = threading.Thread(target=_do_insert)
            t2 = threading.Thread(target=_do_toggle)
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(outcomes.values()), [200, 409], f"insert+toggle trial {trial}: {outcomes}")
            if outcomes["insert"] == 200:
                expected_inserts += 1

        mix_notes = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc_mix)}).json()["notes"]
        self.assertEqual(len(mix_notes), expected_inserts)

    def test_doc_read_app_open_and_mutations_reject_md_hardlink_and_fifo(self) -> None:
        secret = self._write_doc(".ssh/secret.md", "# Secret\n\nToken.\n")
        hard = self.tmp / "hard_secret.md"
        os.link(secret, hard)

        with patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run:
            r_read = self.client.post("/api/plugins/imark/doc/read", json={"path": str(hard)})
            self.assertEqual(r_read.status_code, 403)
            self.assertEqual(r_read.json()["error"], "safety_denied")

            r_open = self.client.post("/api/plugins/imark/app/open", json={"path": str(hard)})
            self.assertEqual(r_open.status_code, 403)
            self.assertEqual(r_open.json()["error"], "safety_denied")

            st = os.stat(hard)
            stamp = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
            r_ins = self.client.post(
                "/api/plugins/imark/comment/insert",
                json={"path": str(hard), "body": "note", "stamp": stamp},
            )
            self.assertEqual(r_ins.status_code, 403)
            self.assertEqual(r_ins.json()["error"], "safety_denied")

            r_save = self.client.post(
                "/api/plugins/imark/doc/save",
                json={"path": str(hard), "text": "# Overwritten\n", "stamp": stamp},
            )
            self.assertEqual(r_save.status_code, 403)
            self.assertEqual(r_save.json()["error"], "safety_denied")
            mock_run.assert_not_called()

        fifo_md = self.tmp / "x.md"
        os.mkfifo(fifo_md)
        with patch.object(self.api_mod._tools_mod.subprocess, "run") as mock_run:
            r_fifo_read = self._post_bounded("/doc/read", {"path": str(fifo_md)}, fifo_md)
            self.assertIn(r_fifo_read.status_code, (400, 403))
            self.assertIn(r_fifo_read.json()["error"], ("unreadable_file", "safety_denied"))

            r_fifo_open = self._post_bounded("/app/open", {"path": str(fifo_md)}, fifo_md)
            self.assertIn(r_fifo_open.status_code, (400, 403))
            self.assertIn(r_fifo_open.json()["error"], ("unreadable_file", "safety_denied"))

            fst = os.stat(fifo_md)
            fstamp = {"size": fst.st_size, "mtime_ns": fst.st_mtime_ns}
            r_fifo_save = self._post_bounded(
                "/doc/save",
                {"path": str(fifo_md), "text": "# x\n", "stamp": fstamp},
                fifo_md,
            )
            self.assertIn(r_fifo_save.status_code, (400, 403))
            self.assertIn(r_fifo_save.json()["error"], ("unreadable_file", "safety_denied"))
            mock_run.assert_not_called()

    def test_undo_rejects_stale_client_stamp_when_file_unchanged(self) -> None:
        doc = self._write_doc("undo_stale_client.md", "# Undo Stale\n\nInitial.\n")
        stamp0 = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["stamp"]

        r_save = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc), "text": "# Undo Stale\n\nEdited.\n", "stamp": stamp0},
        )
        self.assertEqual(r_save.status_code, 200)

        # File is unchanged since the last write, but client sends stale stamp0.
        r_undo = self.client.post(
            "/api/plugins/imark/doc/undo",
            json={"path": str(doc), "stamp": stamp0},
        )
        self.assertEqual(r_undo.status_code, 409)
        self.assertEqual(r_undo.json()["error"], "file_changed")
        self.assertEqual(doc.read_text(encoding="utf-8"), "# Undo Stale\n\nEdited.\n")

    def test_concurrent_case_alias_mutations_do_not_lose_updates(self) -> None:
        doc = self._write_doc("alias.md", "# Alias Race\n\nAlpha beta.\n")
        alias = self.tmp / "ALIAS.MD"
        if not alias.exists():
            self.skipTest("filesystem is case-sensitive")

        ins_200s = 0
        for trial in range(40):
            stamp = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["stamp"]
            barrier = threading.Barrier(2)
            statuses: list[int] = []
            lock = threading.Lock()

            def _run_insert(target: Path, idx: int) -> None:
                barrier.wait(timeout=5.0)
                res = self.client.post(
                    "/api/plugins/imark/comment/insert",
                    json={
                        "path": str(target),
                        "quote": "Alpha",
                        "body": f"alias-{trial}-{idx}",
                        "afterLine": 2,
                        "stamp": stamp,
                    },
                )
                with lock:
                    statuses.append(res.status_code)

            t1 = threading.Thread(target=_run_insert, args=(doc, 0))
            t2 = threading.Thread(target=_run_insert, args=(alias, 1))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(statuses), [200, 409], f"case-alias trial {trial}: {statuses}")
            ins_200s += 1

        notes = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["notes"]
        self.assertEqual(len(notes), ins_200s)

    def test_concurrent_unicode_normalization_alias_mutations_do_not_lose_updates(self) -> None:
        nfc_name = unicodedata.normalize("NFC", "café.md")
        nfd_name = unicodedata.normalize("NFD", "café.md")
        doc = self._write_doc(nfc_name, "# NFD Alias Race\n\nAlpha beta.\n")
        alias = self.tmp / nfd_name
        try:
            same = os.path.samefile(doc, alias)
        except OSError:
            same = False
        if not same:
            self.skipTest("filesystem does not alias NFC and NFD filenames")

        ins_200s = 0
        for trial in range(40):
            stamp = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["stamp"]
            barrier = threading.Barrier(2)
            statuses: list[int] = []
            lock = threading.Lock()

            def _run_insert(target: Path, idx: int) -> None:
                barrier.wait(timeout=5.0)
                res = self.client.post(
                    "/api/plugins/imark/comment/insert",
                    json={
                        "path": str(target),
                        "quote": "Alpha",
                        "body": f"nfd-alias-{trial}-{idx}",
                        "afterLine": 2,
                        "stamp": stamp,
                    },
                )
                with lock:
                    statuses.append(res.status_code)

            t1 = threading.Thread(target=_run_insert, args=(doc, 0))
            t2 = threading.Thread(target=_run_insert, args=(alias, 1))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(sorted(statuses), [200, 409], f"nfd-alias trial {trial}: {statuses}")
            ins_200s += 1

        notes = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)}).json()["notes"]
        self.assertEqual(len(notes), ins_200s)

    def test_doc_stat_canonical_path_and_ascii_mtime_ns_str(self) -> None:
        doc = self._write_doc("stat_target.md", "# Stat\n\nBody.\n")
        read_res = self.client.post("/api/plugins/imark/doc/read", json={"path": str(doc)})
        self.assertEqual(read_res.status_code, 200)
        read_data = read_res.json()
        self.assertEqual(read_data["canonicalPath"], str(doc.resolve()))

        stat_res = self.client.post("/api/plugins/imark/doc/stat", json={"path": str(doc)})
        self.assertEqual(stat_res.status_code, 200)
        stat_data = stat_res.json()
        self.assertEqual(stat_data["canonicalPath"], str(doc.resolve()))
        self.assertEqual(stat_data["stamp"], read_data["stamp"])

        missing_res = self.client.post("/api/plugins/imark/doc/stat", json={"path": str(self.tmp / "missing.md")})
        self.assertEqual(missing_res.status_code, 404)

        bad_stamp = dict(read_data["stamp"])
        bad_stamp["mtime_ns_str"] = "١٢٣"
        bad_save = self.client.post(
            "/api/plugins/imark/doc/save",
            json={"path": str(doc), "text": "# Updated\n", "stamp": bad_stamp},
        )
        self.assertEqual(bad_save.status_code, 400)

    def test_review_decide_acknowledge_validation_and_pending_recovery(self) -> None:
        from core.handshake import request_review

        doc = self._write_doc("review_api.md", "# Plan\n\nAlpha paragraph.\n")
        other = self._write_doc("other_api.md", "# Other\n")
        req = request_review(doc, session_id="sess-1", profile="default")

        # Validation errors: unknown nonce, wrong profile, wrong session, wrong path
        self.assertEqual(
            self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": "000000000000", "decision": "approve"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": req.nonce, "decision": "approve", "profile": "wrong-prof"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": req.nonce, "decision": "approve", "sessionId": "sess-other"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": req.nonce, "decision": "approve", "path": str(other)},
            ).status_code,
            409,
        )
        # Cannot acknowledge before decided
        self.assertEqual(
            self.client.post(
                "/api/plugins/imark/review/acknowledge",
                json={"nonce": req.nonce},
            ).status_code,
            409,
        )

        # Decide via POST /review/decide
        events: list[tuple[str, str, dict[str, object]]] = []
        mock_events = types.ModuleType("hermes_cli.plugin_events")
        mock_events.broadcast_plugin_event = lambda pid, ev, payload=None: events.append((pid, ev, payload or {}))  # type: ignore[attr-defined]
        hermes_cli_pkg = types.ModuleType("hermes_cli")
        hermes_cli_pkg.plugin_events = mock_events  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli_pkg, "hermes_cli.plugin_events": mock_events}):
            res = self.client.post(
                "/api/plugins/imark/review/decide",
                json={
                    "nonce": req.nonce,
                    "decision": "request-changes",
                    "sessionId": "sess-1",
                    "path": str(doc),
                    "profile": "default",
                },
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["nonce"], req.nonce)
            self.assertEqual(data["sessionId"], "sess-1")
            self.assertEqual(data["deliveryState"], "decided")
            self.assertIn("THE REVIEWER DID NOT APPROVE THIS", data["formattedPrompt"])
            self.assertFalse(data["alreadyDecided"])
            # Pending files preserved before acknowledge
            self.assertTrue(req.pending_file.exists())
            self.assertTrue(req.decision_file.exists())
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][1], "review.decided")

            # Repeated decision with same verdict is idempotent & does not re-broadcast
            rep = self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": req.nonce, "decision": "request-changes"},
            )
            self.assertEqual(rep.status_code, 200)
            self.assertTrue(rep.json()["alreadyDecided"])
            self.assertEqual(len(events), 1)

            # Switching verdict is rejected
            conflict = self.client.post(
                "/api/plugins/imark/review/decide",
                json={"nonce": req.nonce, "decision": "approve"},
            )
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["error"], "verdict_conflict")

        # Pending recovery returns unacknowledged decided review
        pend = self.client.get("/api/plugins/imark/review/pending", params={"sessionId": "sess-1"})
        self.assertEqual(pend.status_code, 200)
        self.assertEqual(len(pend.json()["reviews"]), 1)
        self.assertEqual(pend.json()["reviews"][0]["status"], "decided")

        # Acknowledge cleans up files and clears pending
        ack = self.client.post("/api/plugins/imark/review/acknowledge", json={"nonce": req.nonce})
        self.assertEqual(ack.status_code, 200)
        self.assertTrue(ack.json()["acknowledged"])
        self.assertEqual(ack.json()["deliveryState"], "acknowledged")
        self.assertFalse(req.pending_file.exists())
        self.assertFalse(req.decision_file.exists())
        self.assertEqual(self.client.get("/api/plugins/imark/review/pending").json()["reviews"], [])

    def test_simulated_app_decision_detected_and_broadcast_via_pending_poll(self) -> None:
        from core.handshake import request_review

        doc = self._write_doc("app_decide.md", "# App Decide\n\nBody.\n")
        req = request_review(doc, session_id="sess-app", profile="default")

        # Simulate native Imark.app writing <nonce>.decision.json
        req.decision_file.write_text(
            json.dumps({"decision": "approve", "at": "2026-11-26T12:10:00Z"}),
            encoding="utf-8",
        )

        events: list[tuple[str, str, dict[str, object]]] = []
        mock_events = types.ModuleType("hermes_cli.plugin_events")
        mock_events.broadcast_plugin_event = lambda pid, ev, payload=None: events.append((pid, ev, payload or {}))  # type: ignore[attr-defined]
        hermes_cli_pkg = types.ModuleType("hermes_cli")
        hermes_cli_pkg.plugin_events = mock_events  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli_pkg, "hermes_cli.plugin_events": mock_events}):
            res = self.client.get("/api/plugins/imark/review/pending")
            self.assertEqual(res.status_code, 200)
            reviews = res.json()["reviews"]
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0]["nonce"], req.nonce)
            self.assertEqual(reviews[0]["status"], "decided")
            self.assertTrue(reviews[0]["approved"])
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][1], "review.decided")
            self.assertEqual(events[0][2]["sessionId"], "sess-app")

            # Duplicate poll does not re-broadcast
            res2 = self.client.get("/api/plugins/imark/review/pending")
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(len(events), 1)
