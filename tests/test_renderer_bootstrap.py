"""Verification tests for the sandboxed Imark bootstrap renderer and delivery path."""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import types
from typing import Any
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
RENDERER_DIR = REPO_ROOT / "renderer"
DIST_DIR = RENDERER_DIR / "dist"
BOOTSTRAP_HTML = DIST_DIR / "bootstrap.html"
BOOTSTRAP_CLIENT_JS = REPO_ROOT / "desktop" / "bootstrap_client.mjs"

TINY_PNG_B64 = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _load_api_module(hermes_home: Path, pending_dir: Path) -> tuple[Any, dict[str, Any]]:
    old_hermes = os.environ.get("HERMES_HOME")
    old_pending = os.environ.get("IMARK_PENDING_DIR")
    os.environ["HERMES_HOME"] = str(hermes_home)
    os.environ["IMARK_PENDING_DIR"] = str(pending_dir)

    agent_pkg = types.ModuleType("agent")
    mock_fs = types.ModuleType("agent.file_safety")
    mock_fs.get_read_block_error = lambda path: None  # type: ignore[attr-defined]
    mock_fs.get_write_denied_error = lambda path, **kw: None  # type: ignore[attr-defined]
    agent_pkg.file_safety = mock_fs  # type: ignore[attr-defined]

    plugins_pkg = types.ModuleType("plugins")
    mock_storage = types.ModuleType("plugins.plugin_storage")
    mock_storage.plugin_data_dir = lambda name: hermes_home / "plugin-data" / name  # type: ignore[attr-defined]
    plugins_pkg.plugin_storage = mock_storage  # type: ignore[attr-defined]

    saved_mods = {
        k: sys.modules.get(k)
        for k in ("agent", "agent.file_safety", "plugins", "plugins.plugin_storage", "hermes_dashboard_bootstrap_test")
    }
    sys.modules["agent"] = agent_pkg
    sys.modules["agent.file_safety"] = mock_fs
    sys.modules["plugins"] = plugins_pkg
    sys.modules["plugins.plugin_storage"] = mock_storage

    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_bootstrap_test",
        REPO_ROOT / "dashboard" / "plugin_api.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_dashboard_bootstrap_test"] = mod
    spec.loader.exec_module(mod)

    restore = {
        "old_hermes": old_hermes,
        "old_pending": old_pending,
        "saved_mods": saved_mods,
    }
    return mod, restore


def _restore_env(restore: dict[str, Any]) -> None:
    for name, prev in restore["saved_mods"].items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev
    if restore["old_hermes"] is None:
        os.environ.pop("HERMES_HOME", None)
    else:
        os.environ["HERMES_HOME"] = restore["old_hermes"]
    if restore["old_pending"] is None:
        os.environ.pop("IMARK_PENDING_DIR", None)
    else:
        os.environ["IMARK_PENDING_DIR"] = restore["old_pending"]


def _load_webapp_preview_assets() -> tuple[str, str]:
    hermes_src = Path(os.environ.get("HERMES_AGENT_SOURCE", str(Path.home() / ".hermes" / "hermes-agent")))
    wp_path = hermes_src / "hermes_cli" / "webapp_previews.py"
    if not wp_path.is_file():
        raise FileNotFoundError(f"HERMES_AGENT_SOURCE webapp_previews.py not found at {wp_path}")
    text = wp_path.read_text(encoding="utf-8")
    ns: dict[str, Any] = {}
    # Extract PREVIEW_HTML, GUEST_SANDBOX, _GUEST_SOURCES, GUEST_POLICY without importing hermes_cli
    tree = compile(text, str(wp_path), "exec")
    # Evaluate only the string constants safely
    import ast
    mod_ast = ast.parse(text)
    assigns = [
        node for node in mod_ast.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id in {"_GUEST_SOURCES", "PREVIEW_POLICY", "GUEST_SANDBOX", "GUEST_POLICY", "PREVIEW_HTML"}
            for t in node.targets
        )
    ]
    sub_mod = ast.Module(body=assigns, type_ignores=[])
    exec(compile(sub_mod, str(wp_path), "exec"), ns)
    return ns["PREVIEW_HTML"], ns["GUEST_POLICY"]


class BootstrapBuildAndApiTests(unittest.TestCase):
    def test_bootstrap_size_csp_and_pinned_hashes(self) -> None:
        self.assertTrue(BOOTSTRAP_HTML.is_file(), "Missing renderer/dist/bootstrap.html")
        html = BOOTSTRAP_HTML.read_text(encoding="utf-8")
        data_url = "data:text/html;base64," + base64.b64encode(html.encode("utf-8")).decode("ascii")
        self.assertLess(len(data_url), 1024 * 1024, f"Bootstrap data URL too large: {len(data_url)}")
        self.assertLess(len(data_url), 64 * 1024, f"Expected compact bootstrap data URL, got {len(data_url)}")

        csp_match = re.search(r'<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"', html)
        assert csp_match is not None
        csp = csp_match.group(1)
        for directive in (
            "default-src 'none'",
            "img-src data:",
            "font-src data:",
            "connect-src 'none'",
            "frame-src 'none'",
            "object-src 'none'",
            "form-action 'none'",
            "base-uri 'none'",
        ):
            self.assertIn(directive, csp)

        script_bodies = re.findall(r"<script>([\s\S]*?)</script>", html)
        self.assertEqual(len(script_bodies), 1)
        expected_hash = f"'sha256-{base64.b64encode(hashlib.sha256(script_bodies[0].encode('utf-8')).digest()).decode('ascii')}'"
        script_src_match = re.search(r"script-src\s+([^;]+)", csp)
        assert script_src_match is not None
        self.assertEqual(script_src_match.group(1).split(), [expected_hash, "blob:"])
        self.assertNotIn("'unsafe-inline'", script_src_match.group(1))
        self.assertNotIn("'unsafe-eval'", csp)

        # Verify pinned EXPECTED_PARTS hashes and byte lengths match dist files
        for name in ("bundle.css", "mermaid.js", "bundle.js"):
            raw = (DIST_DIR / name).read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            self.assertIn(f'"id":"{name}"', script_bodies[0])
            self.assertIn(f'"sha256":"{sha}"', script_bodies[0])
            self.assertIn(f'"byteLength":{len(raw)}', script_bodies[0])

    def test_reproducible_bootstrap_build(self) -> None:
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

            built_sha = hashlib.sha256((tmp_renderer / "dist" / "bootstrap.html").read_bytes()).hexdigest()
            committed_sha = hashlib.sha256(BOOTSTRAP_HTML.read_bytes()).hexdigest()
            self.assertEqual(built_sha, committed_sha)

    def test_plugin_api_renderer_bootstrap_absent_and_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hermes_home = tmp_path / "hermes"
            pending_dir = tmp_path / "pending"
            hermes_home.mkdir()
            pending_dir.mkdir()
            api_mod, restore = _load_api_module(hermes_home, pending_dir)
            try:
                app = FastAPI()
                app.include_router(api_mod.router, prefix="/api/plugins/imark")
                client = TestClient(app)

                absent_dir = tmp_path / "missing-dist"
                with patch.object(api_mod, "_RENDERER_BOOTSTRAP_CANDIDATES", (absent_dir,)):
                    r404 = client.get("/api/plugins/imark/renderer-bootstrap")
                    self.assertEqual(r404.status_code, 404)
                    self.assertEqual(r404.json()["error"], "renderer_not_shipped")

                r200 = client.get("/api/plugins/imark/renderer-bootstrap")
                self.assertEqual(r200.status_code, 200)
                body = r200.json()
                self.assertEqual(body["ok"], True)
                self.assertEqual(body["protocol"], "imark-bootstrap/v1")
                self.assertEqual(body["bootstrapHtml"], BOOTSTRAP_HTML.read_text(encoding="utf-8"))
                self.assertEqual([p["id"] for p in body["parts"]], ["bundle.css", "mermaid.js", "bundle.js"])
                for part in body["parts"]:
                    raw = (DIST_DIR / part["id"]).read_bytes()
                    self.assertEqual(part["byteLength"], len(raw))
                    self.assertEqual(part["sha256"], hashlib.sha256(raw).hexdigest())
            finally:
                _restore_env(restore)

    def test_real_hermes_mount_auth(self) -> None:
        hermes_src = Path(os.environ.get("HERMES_AGENT_SOURCE", str(Path.home() / ".hermes" / "hermes-agent")))
        self.assertTrue((hermes_src / "hermes_cli" / "web_server.py").is_file(), f"HERMES_AGENT_SOURCE not found at {hermes_src}")

        with tempfile.TemporaryDirectory(prefix="imark-real-auth-") as tmp:
            tmp_path = Path(tmp)
            hermes_home = tmp_path / "hermes"
            pending_dir = tmp_path / "pending"
            hermes_home.mkdir()
            pending_dir.mkdir()
            probe_script = tmp_path / "check_real_mount_auth.py"
            probe_script.write_text(
                "\n".join([
                    "import hashlib, json, sys",
                    f"sys.path.insert(0, {str(hermes_src)!r})",
                    "sys._hermes_pin_default_home = True",
                    "import hermes_bootstrap  # noqa: F401",
                    "from hermes_cli import web_server as ws",
                    "import hermes_cli.web_server_dashboard as wsd",
                    "from hermes_cli.plugin_isolation import import_user_code",
                    "from fastapi.testclient import TestClient",
                    f"mod = import_user_code({str(REPO_ROOT / 'dashboard' / 'plugin_api.py')!r}, 'hermes_dashboard_plugin_imark')",
                    "ws.app.include_router(mod.router, prefix='/api/plugins/imark')",
                    "routes = ws.app.router.routes",
                    "mine = [r for r in routes if getattr(r, 'path', '') == '/api/plugins/imark/renderer-bootstrap']",
                    "for r in mine:",
                    "    routes.remove(r)",
                    "    routes.insert(0, r)",
                    "async def _allow(name):",
                    "    return False",
                    "wsd._plugin_api_request_refused = _allow",
                    "ws._plugin_api_request_refused = _allow",
                    "client = TestClient(ws.app, base_url='http://127.0.0.1')",
                    "r_none = client.get('/api/plugins/imark/renderer-bootstrap')",
                    "r_bad = client.get('/api/plugins/imark/renderer-bootstrap', headers={'X-Hermes-Session-Token': 'wrong-token'})",
                    "r_ok = client.get('/api/plugins/imark/renderer-bootstrap', headers={'X-Hermes-Session-Token': ws._SESSION_TOKEN})",
                    "body = r_ok.json() if r_ok.status_code == 200 else None",
                    "print(json.dumps({",
                    "    'no_token': r_none.status_code,",
                    "    'bad_token': r_bad.status_code,",
                    "    'ok_token': r_ok.status_code,",
                    "    'protocol': body['protocol'] if body else None,",
                    "    'parts': [(p['id'], p['byteLength'], p['sha256']) for p in body['parts']] if body else None,",
                    "}))",
                ]),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["HERMES_HOME"] = str(hermes_home)
            env["IMARK_PENDING_DIR"] = str(pending_dir)
            proc = subprocess.run(
                [sys.executable, str(probe_script)],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            result = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(result["no_token"], 401)
            self.assertEqual(result["bad_token"], 401)
            self.assertEqual(result["ok_token"], 200)
            self.assertEqual(result["protocol"], "imark-bootstrap/v1")
            expected = [
                [name, len((DIST_DIR / name).read_bytes()), hashlib.sha256((DIST_DIR / name).read_bytes()).hexdigest()]
                for name in ("bundle.css", "mermaid.js", "bundle.js")
            ]
            self.assertEqual(result["parts"], expected)


class BootstrapBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._tmp_path = Path(cls._tmp.name)
        cls._hermes_home = cls._tmp_path / "hermes"
        cls._pending_dir = cls._tmp_path / "pending"
        cls._hermes_home.mkdir()
        cls._pending_dir.mkdir()

        cls._api_mod, cls._restore = _load_api_module(cls._hermes_home, cls._pending_dir)
        cls._bootstrap_payload = cls._api_mod.get_renderer_bootstrap()
        cls._preview_html, cls._guest_policy = _load_webapp_preview_assets()
        cls._bootstrap_client_src = BOOTSTRAP_CLIENT_JS.read_text(encoding="utf-8")

        outer_self = cls

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                req_path = self.path.split("?", 1)[0]
                if req_path == "/api/plugins/imark/renderer-bootstrap":
                    raw = json.dumps(outer_self._bootstrap_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if req_path == "/desktop/bootstrap_client.mjs":
                    raw = outer_self._bootstrap_client_src.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if req_path == "/assets/webapp-guest.html":
                    raw = outer_self._preview_html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Security-Policy", outer_self._guest_policy)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if req_path == "/host-native.html":
                    raw = outer_self._native_host_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if req_path == "/host-webapp.html":
                    raw = outer_self._webapp_host_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if req_path == "/host-negative.html":
                    raw = outer_self._negative_host_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        cls._server = ReusableTCPServer(("127.0.0.1", 0), Handler)
        cls._port = cls._server.server_address[1]
        cls._base_url = f"http://127.0.0.1:{cls._port}"
        cls._thread = threading.Thread(target=cls._server.serve_forever, daemon=True)
        cls._thread.start()

        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._browser.close()
        cls._pw.stop()
        cls._server.shutdown()
        cls._server.server_close()
        _restore_env(cls._restore)
        cls._tmp.cleanup()

    @classmethod
    def _native_host_html(cls) -> str:
        return """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
<div id="host-status">idle</div>
<script type="module">
import { createBootstrapController, toBootstrapDataUrl } from '/desktop/bootstrap_client.mjs';

window.__messages = [];
window.__states = [];
window.__roguePosted = false;
const res = await fetch('/api/plugins/imark/renderer-bootstrap');
const bundle = await res.json();
window.__bundle = bundle;

const frame = document.createElement('iframe');
frame.id = 'guest';
frame.sandbox = 'allow-scripts';
frame.loading = 'lazy';
frame.referrerPolicy = 'no-referrer';
frame.style.cssText = 'width:900px;height:700px;border:0;';

const ctrl = createBootstrapController({
  frame,
  onStateChange: (s) => {
    window.__states.push(s);
    document.getElementById('host-status').textContent = `${s.phase}:${s.code || ''}`;
  },
});
window.__ctrl = ctrl;
window.__frame = frame;

let rogueMounted = false;
window.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'rogue-sent-all') {
    window.__stateAfterRogue = ctrl.getState();
    window.__roguePosted = true;
    return;
  }
  ctrl.handleMessage(event);
  if (event.source === frame.contentWindow) {
    window.__messages.push(event.data);
    if (
      new URLSearchParams(location.search).get('rogue') === '1' &&
      !rogueMounted &&
      event.data &&
      event.data.type === 'bootstrapReady'
    ) {
      rogueMounted = true;
      const rogue = document.createElement('iframe');
      rogue.id = 'rogue';
      rogue.sandbox = 'allow-scripts';
      rogue.srcdoc = `<!doctype html><script>
        parent.postMessage({type:'bootstrapReady', protocol:'imark-bootstrap/v1', bootNonce:'00112233445566778899aabbccddeeff'}, '*');
        parent.postMessage({type:'ready'}, '*');
        parent.postMessage({type:'bootstrapError', protocol:'imark-bootstrap/v1', code:'hash_mismatch', message:'spoofed'}, '*');
        parent.postMessage({type:'rogue-sent-all'}, '*');
      <\\/script>`;
      document.body.appendChild(rogue);
    }
  }
});

window.__sendToGuest = (msg) => frame.contentWindow.postMessage(msg, '*');

ctrl.start(bundle);

const url = toBootstrapDataUrl(bundle.bootstrapHtml);
window.__dataUrlLen = url.length;
frame.src = url;
document.body.appendChild(frame);
</script>
</body></html>"""

    @classmethod
    def _webapp_host_html(cls) -> str:
        return """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
<div id="host-status">idle</div>
<script type="module">
import { createBootstrapController } from '/desktop/bootstrap_client.mjs';

window.__messages = [];
window.__states = [];
window.__roguePosted = false;
const res = await fetch('/api/plugins/imark/renderer-bootstrap');
const bundle = await res.json();
window.__bundle = bundle;

const frame = document.createElement('iframe');
frame.id = 'guest';
frame.sandbox = 'allow-scripts';
frame.setAttribute('data-guest-shell', '');
frame.style.cssText = 'width:900px;height:700px;border:0;';

const ctrl = createBootstrapController({
  frame,
  onStateChange: (s) => {
    window.__states.push(s);
    document.getElementById('host-status').textContent = `${s.phase}:${s.code || ''}`;
  },
});
window.__ctrl = ctrl;
window.__frame = frame;

window.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'rogue-sent-all') {
    window.__stateAfterRogue = ctrl.getState();
    window.__roguePosted = true;
    return;
  }
  ctrl.handleMessage(event);
  if (event.source === frame.contentWindow) {
    window.__messages.push(event.data);
  }
});

window.__sendToGuest = (msg) => frame.contentWindow.postMessage(msg, '*');

frame.addEventListener('load', async () => {
  ctrl.start(bundle);
  if (new URLSearchParams(location.search).get('rogue') === '1') {
    const rogue = document.createElement('iframe');
    rogue.id = 'rogue';
    rogue.sandbox = 'allow-scripts';
    rogue.srcdoc = `<!doctype html><script>
      parent.postMessage({type:'bootstrapReady', protocol:'imark-bootstrap/v1', bootNonce:'00112233445566778899aabbccddeeff'}, '*');
      parent.postMessage({type:'ready'}, '*');
      parent.postMessage({type:'bootstrapError', protocol:'imark-bootstrap/v1', code:'hash_mismatch', message:'spoofed'}, '*');
      parent.postMessage({type:'rogue-sent-all'}, '*');
    <\\/script>`;
    document.body.appendChild(rogue);
    await new Promise((resolve) => {
      const check = () => (window.__roguePosted ? resolve() : setTimeout(check, 20));
      check();
    });
  }
  frame.contentWindow.postMessage({
    type: 'hermes-preview-document',
    html: bundle.bootstrapHtml,
    sandbox: 'allow-scripts',
  }, '*');
}, { once: true });

frame.src = '/assets/webapp-guest.html';
document.body.appendChild(frame);
</script>
</body></html>"""

    @classmethod
    def _negative_host_html(cls) -> str:
        return """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
<script type="module">
import { toBootstrapDataUrl } from '/desktop/bootstrap_client.mjs';

window.__messages = [];
const res = await fetch('/api/plugins/imark/renderer-bootstrap');
const bundle = await res.json();
window.__bundle = bundle;

window.addEventListener('message', (event) => {
  const frame = document.getElementById('guest');
  if (frame && event.source === frame.contentWindow) {
    window.__messages.push(event.data);
  }
});

window.__mountFrame = () => {
  const existing = document.getElementById('guest');
  if (existing) existing.remove();
  window.__messages = [];
  const frame = document.createElement('iframe');
  frame.id = 'guest';
  frame.sandbox = 'allow-scripts';
  frame.style.cssText = 'width:900px;height:700px;border:0;';
  frame.src = toBootstrapDataUrl(bundle.bootstrapHtml);
  document.body.appendChild(frame);
  return frame;
};

window.__mountWebappFrame = () => {
  const existing = document.getElementById('guest');
  if (existing) existing.remove();
  window.__messages = [];
  const frame = document.createElement('iframe');
  frame.id = 'guest';
  frame.sandbox = 'allow-scripts';
  frame.style.cssText = 'width:900px;height:700px;border:0;';
  frame.addEventListener('load', () => {
    frame.contentWindow.postMessage({
      type: 'hermes-preview-document',
      html: bundle.bootstrapHtml,
      sandbox: 'allow-scripts',
    }, '*');
  }, { once: true });
  frame.src = '/assets/webapp-guest.html';
  document.body.appendChild(frame);
  return frame;
};

window.__sendToGuest = (msg) => {
  document.getElementById('guest').contentWindow.postMessage(msg, '*');
};

window.__mountRogueAndPostFull = ({ nonce, targetExpr }) => {
  return new Promise((resolve) => {
    const existing = document.getElementById('rogue');
    if (existing) existing.remove();
    const rogue = document.createElement('iframe');
    rogue.id = 'rogue';
    rogue.sandbox = 'allow-scripts';
    const onMsg = (event) => {
      if (event.source !== rogue.contentWindow) return;
      if (event.data === 'rogue-up') {
        rogue.contentWindow.postMessage({ bundle: window.__bundle, nonce }, '*');
      } else if (event.data === 'rogue-done') {
        window.removeEventListener('message', onMsg);
        resolve();
      }
    };
    window.addEventListener('message', onMsg);
    rogue.srcdoc = `<!doctype html><script>
      window.addEventListener('message', (event) => {
        const b = event.data.bundle;
        const n = event.data.nonce;
        const t = ${targetExpr};
        const sid = 'rogue-session-000001';
        t.postMessage({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: n, sessionId: sid, totalParts: 3 }, '*');
        b.parts.forEach((p, i) => {
          t.postMessage({
            type: 'bootstrapPart',
            protocol: b.protocol,
            bootNonce: n,
            sessionId: sid,
            index: i,
            id: p.id,
            kind: p.kind,
            sha256: p.sha256,
            byteLength: p.byteLength,
            data: p.data,
          }, '*');
        });
        parent.postMessage('rogue-done', '*');
      }, { once: true });
      parent.postMessage('rogue-up', '*');
    <\\/script>`;
    document.body.appendChild(rogue);
  });
};
</script>
</body></html>"""

    def _guest_frame(self, page, *, web: bool = False):
        if web:
            matches = [
                f for f in page.frames
                if f.parent_frame is not None and f.parent_frame != page.main_frame
            ]
        else:
            matches = [f for f in page.frames if f.url.startswith("data:text/html")]
        self.assertEqual(len(matches), 1, f"Expected 1 guest frame (web={web}), got {[f.url[:40] for f in page.frames]}")
        return matches[0]

    def _assert_guest_not_executed(self, guest_frame) -> None:
        sentinel = guest_frame.evaluate(
            """() => ({
                imarkMermaid: typeof window.imarkMermaid,
                mermaid: typeof window.mermaid,
                scripts: document.scripts.length,
                partStyles: document.querySelectorAll('style[data-part-id]').length,
            })"""
        )
        self.assertEqual(sentinel["imarkMermaid"], "undefined")
        self.assertEqual(sentinel["mermaid"], "undefined")
        self.assertEqual(sentinel["scripts"], 1)
        self.assertEqual(sentinel["partStyles"], 0)

    def _assert_positive_render(self, page, external_requests: list[str], console_errors: list[str]) -> None:
        try:
            page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=15000)
        except Exception as exc:
            msgs = page.evaluate("() => window.__messages")
            states = page.evaluate("() => window.__states")
            raise AssertionError(f"Timed out waiting for ready. msgs={msgs}, states={states}, console_errors={console_errors}") from exc

        is_web = "/host-webapp.html" in page.url
        frame = page.frame_locator("#guest")
        guest_frame = frame.frame_locator("iframe") if is_web else frame
        raw_guest = self._guest_frame(page, web=is_web)

        self.assertEqual(guest_frame.locator("#imark-bootstrap-status").count(), 0)

        md = "\n".join([
            "# Bootstrap Verification",
            "",
            "Inline math $E = mc^2$ and text.",
            "",
            "```mermaid",
            "%%{init: {\"securityLevel\": \"loose\"}}%%",
            "graph TD",
            "  A[Host] --> B[Bootstrap]",
            "  B --> C[<img src=x onerror=\"window.__xss='mermaidimg'\">]",
            "  click A call window.__xssfn()",
            "  click B href \"javascript:window.__xss='mhref'\"",
            "```",
            "",
            "![diagram](diagram.png)",
            "![badjs](badjs.png)",
            "![badhtml](badhtml.png)",
            "![badsvg](badsvg.svg)",
            "![badurl](badurl.png)",
            "![badattr](badattr.png)",
            "",
            "<script>window.__xss = 'script';</script>",
            "<img src=\"x\" onerror=\"window.__xss = 'onerror'\">",
            "<svg><script>window.__xss = 'svgscript'</script></svg>",
            "<svg onload=\"window.__xss = 'svgonload'\"></svg>",
            "<iframe srcdoc=\"<script>parent.__xss = 'srcdoc'</script>\"></iframe>",
            "<object data=\"data:text/html,<script>parent.__xss = 'obj'</script>\"></object>",
            "<embed src=\"data:text/html,x\">",
            "<script src=\"blob:null/00000000-0000-0000-0000-000000000000\"></script>",
            "<meta http-equiv=\"refresh\" content=\"0;url=data:text/html,x\">",
            "<base href=\"https://evil.example/\">",
            "<style>@import url(https://evil.example/x.css);</style>",
            "<form action=\"https://evil.example\"><button>b</button></form>",
            "<a href=\"javascript:window.__xss = 'jslink'\">bad</a>",
            "",
            '<!-- imark quote="Inline math" by="alice" at="2026-11-26T00:00:00Z"\nVerified note\n-->',
            "",
        ])

        hostile_images = {
            "diagram.png": TINY_PNG_B64,
            "badjs.png": "javascript:window.__xss='imgjs'",
            "badhtml.png": "data:text/html,<script>window.__xss='imghtml'</script>",
            "badsvg.svg": "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' onload=\"window.__xss='svg'\"><script>window.__xss='svgs'</script></svg>",
            "badurl.png": "https://evil.example/track.png",
            "badattr.png": '" onerror="window.__xss=\'attr\'',
        }

        raw_guest.evaluate("() => { window.__xssfn = () => { window.__xssfnCalled = true; }; }")
        page.evaluate(
            """({ md, imgs }) => window.__sendToGuest({
              type: 'render',
              markdown: md,
              path: '/tmp/doc.md',
              theme: 'light" onload="window.__xss=1',
              localImages: imgs,
              revision: 'rev-1"><img src=x onerror=window.__xss=1>',
            })""",
            {"md": md, "imgs": hostile_images},
        )

        page.wait_for_function("() => window.__messages.some(m => m.type === 'rendered')", timeout=15000)
        for el in raw_guest.query_selector_all(".mermaid-block .node, .mermaid-block a, #content a"):
            try:
                el.click(timeout=500, force=True)
            except Exception:
                pass
        page.wait_for_timeout(200)

        self.assertEqual(guest_frame.locator("h1").inner_text(), "Bootstrap Verification")
        self.assertGreaterEqual(guest_frame.locator(".mermaid-block svg").count(), 1)
        self.assertGreaterEqual(guest_frame.locator(".katex").count(), 1)
        self.assertEqual(guest_frame.locator("img[src^='data:image/png;base64,']").count(), 1)
        self.assertEqual(guest_frame.locator(".note-dot").count(), 1)
        self.assertEqual(guest_frame.locator("#content script").count(), 0)

        guest_security = raw_guest.evaluate(
            """() => ({
                xss: window.__xss === undefined ? null : window.__xss,
                xssfnCalled: window.__xssfnCalled === undefined ? null : window.__xssfnCalled,
                imarkMermaid: typeof window.imarkMermaid,
                imgSrcs: [...document.querySelectorAll('#content img')].map(i => i.getAttribute('src')),
            })"""
        )
        self.assertIsNone(guest_security["xss"])
        self.assertIsNone(guest_security["xssfnCalled"])
        self.assertNotEqual(guest_security["imarkMermaid"], "undefined")
        data_imgs = [s for s in guest_security["imgSrcs"] if s and s.startswith("data:image/png;base64,")]
        self.assertEqual(len(data_imgs), 1)
        self.assertFalse(
            any(
                s and (s.startswith(("javascript:", "data:text/html", "data:image/svg+xml", "https://")) or "onerror" in s)
                for s in guest_security["imgSrcs"]
            )
        )
        self.assertEqual(external_requests, [])
        unexpected_errors = [e for e in console_errors if "Content Security Policy" not in e]
        self.assertEqual(unexpected_errors, [])

    def test_positive_native_src_data_url_and_mermaid(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        external_requests: list[str] = []
        console_errors: list[str] = []
        page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
        page.on("console", lambda msg: console_errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on(
            "request",
            lambda req: external_requests.append(req.url)
            if not req.url.startswith((self._base_url, "data:", "blob:"))
            else None,
        )
        try:
            page.goto(f"{self._base_url}/host-native.html")
            self._assert_positive_render(page, external_requests, console_errors)
            url_len = page.evaluate("() => window.__dataUrlLen")
            self.assertLess(url_len, 1024 * 1024)
            states = page.evaluate("() => window.__states")
            self.assertEqual(states[0]["phase"], "loading")
            self.assertEqual(states[-1]["phase"], "ready")
        finally:
            context.close()

    def test_positive_webapp_intermediary_and_mermaid(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        external_requests: list[str] = []
        console_errors: list[str] = []
        page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
        page.on("console", lambda msg: console_errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on(
            "request",
            lambda req: external_requests.append(req.url)
            if not req.url.startswith((self._base_url, "data:", "blob:", "about:"))
            else None,
        )
        try:
            page.goto(f"{self._base_url}/host-webapp.html")
            try:
                page.wait_for_function(
                    "() => Array.isArray(window.__messages) && window.__messages.some(m => m.type === 'hermes-guest-loaded')",
                    timeout=5000,
                )
            except Exception as exc:
                msgs = page.evaluate("() => window.__messages")
                raise AssertionError(f"Timed out waiting for hermes-guest-loaded. msgs={msgs}, console_errors={console_errors}") from exc
            self._assert_positive_render(page, external_requests, console_errors)
        finally:
            context.close()

    def _run_negative_case(self, page, script_fn: str, expected_code: str, *, web: bool = False) -> None:
        mount_expr = "window.__mountWebappFrame()" if web else "window.__mountFrame()"
        page.evaluate(f"() => {mount_expr}")
        page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapReady')", timeout=5000)
        nonce = page.evaluate("() => window.__messages.find(m => m.type === 'bootstrapReady').bootNonce")
        page.evaluate(script_fn, nonce)
        page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapError')", timeout=5000)
        msgs = page.evaluate("() => window.__messages")
        err = next(m for m in msgs if m["type"] == "bootstrapError")
        self.assertEqual(err["code"], expected_code)
        self.assertFalse(any(m["type"] == "ready" for m in msgs))

        # Verify ZERO verified parts were applied via realm sentinel and error banner is visible
        frame = page.frame_locator("#guest")
        guest_locator = frame.frame_locator("iframe") if web else frame
        self.assertEqual(guest_locator.locator("#imark-bootstrap-status").get_attribute("data-state"), "error")
        self._assert_guest_not_executed(self._guest_frame(page, web=web))

    def test_host_rejects_rogue_sibling_on_native_and_web(self) -> None:
        for path in ("/host-native.html?rogue=1", "/host-webapp.html?rogue=1"):
            with self.subTest(path=path):
                context = self._browser.new_context(viewport={"width": 960, "height": 760})
                page = context.new_page()
                try:
                    page.goto(f"{self._base_url}{path}")
                    page.wait_for_function("() => window.__roguePosted === true && window.__stateAfterRogue !== undefined", timeout=10000)
                    after_rogue = page.evaluate("() => window.__stateAfterRogue")
                    self.assertEqual(after_rogue["phase"], "loading")
                    self.assertIsNone(after_rogue["code"])
                    page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=15000)
                    states = page.evaluate("() => window.__states")
                    self.assertEqual(states[-1]["phase"], "ready")
                    self.assertFalse(any(s["phase"] == "failed" for s in states))
                finally:
                    context.close()

    def test_guest_reload_restarts_session(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        try:
            page.goto(f"{self._base_url}/host-native.html")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=15000)
            page.evaluate("() => window.__sendToGuest({ type: 'render', markdown: '# Before Reload', path: '/tmp/doc.md', theme: 'light', localImages: {}, revision: 'r1' })")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'rendered')", timeout=15000)
            self.assertEqual(page.frame_locator("#guest").locator("h1").inner_text(), "Before Reload")

            # Reload guest frame after ready -> controller restarts session on new nonce
            page.evaluate("() => { window.__messages = []; window.__frame.src = window.__frame.src; }")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=15000)
            phases = [s["phase"] for s in page.evaluate("() => window.__states")]
            # Must have transitioned through ready -> loading -> ready without failing
            first_ready_idx = phases.index("ready")
            self.assertIn("loading", phases[first_ready_idx + 1 :])
            self.assertEqual(phases[-1], "ready")
            self.assertNotIn("failed", phases)

            page.evaluate("() => window.__sendToGuest({ type: 'render', markdown: '# After Reload', path: '/tmp/doc.md', theme: 'light', localImages: {}, revision: 'r2' })")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'rendered')", timeout=15000)
            self.assertEqual(page.frame_locator("#guest").locator("h1").inner_text(), "After Reload")
        finally:
            context.close()

    def test_negative_security_and_integrity_cases(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        try:
            page.goto(f"{self._base_url}/host-negative.html")
            page.wait_for_function("() => typeof window.__mountFrame === 'function'", timeout=5000)

            # 1. Corrupt byte in bundle.js (after valid bundle.css and mermaid.js) -> NO parts executed!
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0001';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  for (let i = 0; i < 3; i++) {
                    const p = b.parts[i];
                    let data = p.data;
                    if (i === 2) data = '/*' + data.slice(2);
                    window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data });
                  }
                }""",
                "hash_mismatch",
            )

            # 2. Corrupt byte in bundle.css
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0002';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  for (let i = 0; i < 3; i++) {
                    const p = b.parts[i];
                    const data = i === 0 ? 'X' + p.data.slice(1) : p.data;
                    window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data });
                  }
                }""",
                "hash_mismatch",
            )

            # 3. Corrupt byte in middle part (mermaid.js)
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0003m';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  for (let i = 0; i < 3; i++) {
                    const p = b.parts[i];
                    const data = i === 1 ? '/*' + p.data.slice(2) : p.data;
                    window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data });
                  }
                }""",
                "hash_mismatch",
            )

            # 4. Metadata mismatch: sha256 matching altered data (not pinned hash)
            self._run_negative_case(
                page,
                """async (nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-meta-sha';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p0 = b.parts[0];
                  const altered = 'X' + p0.data.slice(1);
                  const buf = new TextEncoder().encode(altered);
                  const digest = await crypto.subtle.digest('SHA-256', buf);
                  const hex = Array.from(new Uint8Array(digest), x => x.toString(16).padStart(2, '0')).join('');
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p0.id, kind: p0.kind, sha256: hex, byteLength: p0.byteLength, data: altered });
                }""",
                "part_metadata_mismatch",
            )

            # 5. Metadata mismatch: wrong part id
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-meta-id';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[0];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: 'wrong.css', kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                }""",
                "part_metadata_mismatch",
            )

            # 6. Metadata mismatch: wrong part kind
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-meta-kind';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[0];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p.id, kind: 'js', sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                }""",
                "part_metadata_mismatch",
            )

            # 7. Session ID changes mid-stream
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: 'session-test-mid-001', totalParts: 3 });
                  const p0 = b.parts[0];
                  const p1 = b.parts[1];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: 'session-test-mid-001', index: 0, id: p0.id, kind: p0.kind, sha256: p0.sha256, byteLength: p0.byteLength, data: p0.data });
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: 'session-test-mid-002', index: 1, id: p1.id, kind: p1.kind, sha256: p1.sha256, byteLength: p1.byteLength, data: p1.data });
                }""",
                "session_mismatch",
            )

            # 8. Reordered parts (index 1 before index 0)
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0003';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[1];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 1, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                }""",
                "out_of_order",
            )

            # 9. Duplicate part (index 0 twice)
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0004';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[0];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                }""",
                "out_of_order",
            )

            # 10. Premature render during receiving_parts
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0005';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[0];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                  window.__sendToGuest({ type: 'render', markdown: '# early' });
                }""",
                "unexpected_message",
            )

            # 11. Wrong bootNonce
            self._run_negative_case(
                page,
                """() => {
                  const b = window.__bundle;
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: 'deadbeef'.repeat(4), sessionId: 'session-test-0006', totalParts: 3 });
                }""",
                "nonce_mismatch",
            )

            # 12. Malformed lone-surrogate data
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-test-0007';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  const p = b.parts[0];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: 0, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: '\\ud800' });
                }""",
                "malformed_part_data",
            )

            # 13. Web intermediary path: corrupt middle part (mermaid.js) -> hash_mismatch + unexecuted realm sentinel
            self._run_negative_case(
                page,
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-web-corrupt';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  for (let i = 0; i < 3; i++) {
                    const p = b.parts[i];
                    const data = i === 1 ? '/*' + p.data.slice(2) : p.data;
                    window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data });
                  }
                }""",
                "hash_mismatch",
                web=True,
            )
        finally:
            context.close()

    def test_rogue_sibling_full_valid_sequence_native_and_web(self) -> None:
        cases = [
            ("native", False, "window.parent.frames[0]"),
            ("web_to_shell", True, "window.parent.frames[0]"),
            ("web_to_nested_guest", True, "window.parent.frames[0].frames[0]"),
        ]
        for label, is_web, target_expr in cases:
            with self.subTest(case=label):
                context = self._browser.new_context(viewport={"width": 960, "height": 760})
                page = context.new_page()
                try:
                    page.goto(f"{self._base_url}/host-negative.html")
                    page.wait_for_function("() => typeof window.__mountFrame === 'function'", timeout=5000)
                    mount_expr = "window.__mountWebappFrame()" if is_web else "window.__mountFrame()"
                    page.evaluate(f"() => {mount_expr}")
                    page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapReady')", timeout=5000)
                    nonce = page.evaluate("() => window.__messages.find(m => m.type === 'bootstrapReady').bootNonce")

                    # Rogue sibling handshakes, receives real nonce + full valid bundle, and posts all parts
                    page.evaluate(
                        "([nonce, targetExpr]) => window.__mountRogueAndPostFull({ nonce, targetExpr })",
                        [nonce, target_expr],
                    )
                    page.wait_for_timeout(300)

                    # Guest must remain in loading state with ZERO executed parts
                    guest = self._guest_frame(page, web=is_web)
                    self._assert_guest_not_executed(guest)
                    msgs_before = page.evaluate("() => window.__messages")
                    self.assertFalse(any(m["type"] in ("ready", "bootstrapError") for m in msgs_before))

                    # Now legitimate host completes bootstrap and reaches ready
                    page.evaluate("""() => {
                      const b = window.__bundle;
                      const n = window.__messages.find(m => m.type === 'bootstrapReady').bootNonce;
                      const sid = 'session-legit-after-rogue';
                      window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: n, sessionId: sid, totalParts: 3 });
                      for (let i = 0; i < 3; i++) {
                        const p = b.parts[i];
                        window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: n, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                      }
                    }""")
                    page.wait_for_function("() => window.__messages.some(m => m.type === 'ready')", timeout=15000)
                    # Post-load replay of bootstrapInit is ignored
                    page.evaluate("""() => {
                      const b = window.__bundle;
                      window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: 'replay', sessionId: 'session-replay-0009', totalParts: 3 });
                    }""")
                    page.wait_for_timeout(100)
                    msgs = page.evaluate("() => window.__messages")
                    self.assertFalse(any(m["type"] == "bootstrapError" for m in msgs))
                finally:
                    context.close()

    def test_negative_partial_set_parts_timeout_and_late_part(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        try:
            page.clock.install()
            page.goto(f"{self._base_url}/host-negative.html")
            page.wait_for_function("() => typeof window.__mountFrame === 'function'", timeout=5000)
            page.evaluate("() => window.__mountFrame()")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapReady')", timeout=5000)
            nonce = page.evaluate("() => window.__messages.find(m => m.type === 'bootstrapReady').bootNonce")

            # Send only parts 0 and 1 (missing part 2)
            page.evaluate(
                """(nonce) => {
                  const b = window.__bundle;
                  const sid = 'session-partial-0001';
                  window.__sendToGuest({ type: 'bootstrapInit', protocol: b.protocol, bootNonce: nonce, sessionId: sid, totalParts: 3 });
                  for (let i = 0; i < 2; i++) {
                    const p = b.parts[i];
                    window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: sid, index: i, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                  }
                }""",
                nonce,
            )
            page.wait_for_timeout(200)
            page.clock.fast_forward(16000)
            page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapError')", timeout=5000)
            err = page.evaluate("() => window.__messages.find(m => m.type === 'bootstrapError')")
            self.assertEqual(err["code"], "parts_timeout")

            # Late final part must NOT execute
            page.evaluate(
                """(nonce) => {
                  const b = window.__bundle;
                  const p = b.parts[2];
                  window.__sendToGuest({ type: 'bootstrapPart', protocol: b.protocol, bootNonce: nonce, sessionId: 'session-partial-0001', index: 2, id: p.id, kind: p.kind, sha256: p.sha256, byteLength: p.byteLength, data: p.data });
                }""",
                nonce,
            )
            page.wait_for_timeout(500)
            self._assert_guest_not_executed(self._guest_frame(page, web=False))
            self.assertFalse(any(m["type"] == "ready" for m in page.evaluate("() => window.__messages")))
        finally:
            context.close()

    def test_negative_init_timeout(self) -> None:
        context = self._browser.new_context(viewport={"width": 960, "height": 760})
        page = context.new_page()
        try:
            page.clock.install()
            page.goto(f"{self._base_url}/host-negative.html")
            page.wait_for_function("() => typeof window.__mountFrame === 'function'", timeout=5000)
            page.evaluate("() => window.__mountFrame()")
            page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapReady')", timeout=5000)
            page.clock.fast_forward(9000)
            page.wait_for_function("() => window.__messages.some(m => m.type === 'bootstrapError')", timeout=5000)
            err = page.evaluate("() => window.__messages.find(m => m.type === 'bootstrapError')")
            self.assertEqual(err["code"], "init_timeout")
            self.assertEqual(page.frame_locator("#guest").locator("#imark-bootstrap-status").get_attribute("data-state"), "error")
            self._assert_guest_not_executed(self._guest_frame(page, web=False))
        finally:
            context.close()
