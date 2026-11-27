"""Headless Chromium integration tests for desktop/plugin.js + renderer/dist/shell.html + plugin_api.py."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_JS_PATH = REPO_ROOT / "desktop" / "plugin.js"

TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _make_mock_file_safety(blocked_reads: set[str]) -> types.ModuleType:
    mod = types.ModuleType("agent.file_safety")

    def _is_protected(path: str) -> bool:
        norm = path.replace("\\", "/")
        return path in blocked_reads or os.path.basename(norm) == ".env" or "/.ssh/" in norm

    def get_read_block_error(path: str) -> str | None:
        if _is_protected(path):
            return f"Access denied: {path} is protected"
        return None

    def get_write_denied_error(path: str, *, verb: str = "Write", entry: bool = False) -> str | None:
        if _is_protected(path):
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


def _load_api_module() -> types.ModuleType:
    api_path = REPO_ROOT / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_imark_it", api_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_dashboard_plugin_imark_it"] = mod
    spec.loader.exec_module(mod)
    return mod


_HARNESS_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    :root {
      --ui-bg: #ffffff;
      --ui-bg-elevated: #f8f9fa;
      --ui-bg-subtle: #f1f3f5;
      --ui-text: #111827;
      --ui-text-secondary: #4b5563;
      --ui-text-tertiary: #6b7280;
      --ui-border: #e5e7eb;
      --ui-danger: #dc2626;
      --ui-font-mono: monospace;
    }
    html, body, #root { margin: 0; padding: 0; height: 100%; font-family: sans-serif; }
  </style>
  <script type="importmap">
  {
    "imports": {
      "react": "/harness/react.js",
      "react/jsx-runtime": "/harness/jsx-runtime.js",
      "@hermes/plugin-sdk": "/harness/sdk.js"
    }
  }
  </script>
</head>
<body>
  <div id="root"></div>
  <script type="module">
    import plugin from '/desktop/plugin.js';
    import {
      __mountRoot,
      __unmountRoot,
      __emitEvent,
      __setProfile,
      __setFocusedProfile,
      __setFocusedSession,
      __setPaneVisible,
      __setEpoch,
    } from '/harness/sdk.js';

    const registrations = [];
    const disposers = [];
    const activeTimers = new Set();
    const activeDomListeners = new Set();
    const eventListeners = new Map();
    const storageMap = new Map();
    const STORAGE_PREFIX = 'imark-harness-storage:';
    const loadStored = (k, d) => {
      if (storageMap.has(k)) return storageMap.get(k);
      try {
        const raw = window.sessionStorage.getItem(STORAGE_PREFIX + k);
        if (raw !== null) {
          const parsed = JSON.parse(raw);
          storageMap.set(k, parsed);
          return parsed;
        }
      } catch {}
      return d;
    };
    const saveStored = (k, v) => {
      storageMap.set(k, v);
      try {
        if (v === null || v === undefined) {
          window.sessionStorage.removeItem(STORAGE_PREFIX + k);
        } else {
          window.sessionStorage.setItem(STORAGE_PREFIX + k, JSON.stringify(v));
        }
      } catch {}
    };

    const ctx = {
      register(entry) {
        registrations.push(entry);
        return () => {};
      },
      onDispose(fn) {
        disposers.push(fn);
      },
      setInterval(fn, ms) {
        const id = window.setInterval(fn, ms);
        activeTimers.add(id);
        return () => { window.clearInterval(id); activeTimers.delete(id); };
      },
      setTimeout(fn, ms) {
        const id = window.setTimeout(fn, ms);
        return () => window.clearTimeout(id);
      },
      addEventListener(target, type, listener, opts) {
        target.addEventListener(type, listener, opts);
        const rec = { target, type, listener, opts };
        activeDomListeners.add(rec);
        return () => {
          target.removeEventListener(type, listener, opts);
          activeDomListeners.delete(rec);
        };
      },
      onEvent(type, listener) {
        if (!eventListeners.has(type)) eventListeners.set(type, new Set());
        eventListeners.get(type).add(listener);
        return () => eventListeners.get(type)?.delete(listener);
      },
      async rest(path, opts = {}) {
        window.__apiCalls.push(path);
        const method = opts.method || 'GET';
        const headers = {};
        let body = undefined;
        if (opts.body !== undefined) {
          headers['Content-Type'] = 'application/json';
          body = JSON.stringify(opts.body);
        }
        const res = await fetch('/api/plugins/imark' + path, { method, headers, body });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const err = new Error(data.message || ('HTTP ' + res.status));
          err.status = res.status;
          err.body = data;
          err.code = data.error || '';
          throw err;
        }
        return data;
      },
      os: {
        openExternal: async (url) => { window.__openedExternal.push(url); return true; },
        writeClipboard: async (txt) => { window.__clipboard = txt; return true; },
      },
      storage: {
        get: (k, d) => loadStored(k, d),
        set: (k, v) => saveStored(k, v),
      },
    };

    window.__apiCalls = [];
    window.__openedExternal = [];
    window.__clipboard = '';
    window.__postedMessages = [];
    window.addEventListener('message', (ev) => {
      window.__postedMessages.push({
        type: ev.data && ev.data.type,
        sameSource: Boolean(document.querySelector('iframe') && ev.source === document.querySelector('iframe').contentWindow),
      });
    });
    window.__emitPluginEvent = (type, payload) => {
      const set = eventListeners.get(type);
      if (set) {
        for (const fn of set) fn({ type, payload });
      }
    };
    window.__setProfile = __setProfile;
    window.__setFocusedProfile = __setFocusedProfile;
    window.__setFocusedSession = __setFocusedSession;
    window.__setPaneVisible = __setPaneVisible;
    window.__setEpoch = __setEpoch;
    window.__unmountRoot = __unmountRoot;
    window.__lifecycleCounts = () => {
      let eventCount = 0;
      for (const set of eventListeners.values()) eventCount += set.size;
      return {
        timers: activeTimers.size,
        domListeners: activeDomListeners.size,
        eventListeners: eventCount,
      };
    };
    window.__disposePlugin = () => {
      while (disposers.length) {
        const fn = disposers.pop();
        fn?.();
      }
    };

    plugin.register(ctx);
    window.__registrations = registrations;
    let currentDirectiveAttrs = null;
    const paneReg = registrations.find((r) => r.area === 'panes');
    const statusReg = registrations.find((r) => r.area === 'statusbar.right');
    const dirReg = registrations.find((r) => r.area === 'transcript.directives');
    const renderHarnessRoot = () => ({
      type: 'div',
      props: {
        style: { display: 'flex', flexDirection: 'column', height: '100%' },
        children: [
          { type: 'div', props: { style: { flex: 1, minHeight: 0 }, children: paneReg.render() } },
          currentDirectiveAttrs !== null && dirReg
            ? {
                type: 'div',
                props: {
                  id: 'directive-slot',
                  children: dirReg.data.render({ attrs: currentDirectiveAttrs, sessionId: 'sess-1', streaming: false }),
                },
              }
            : null,
          statusReg
            ? { type: 'div', props: { id: 'statusbar-slot', children: statusReg.render() } }
            : null,
        ],
      },
    });
    window.__mountDirective = (attrs) => {
      currentDirectiveAttrs = attrs;
      __mountRoot(document.getElementById('root'), renderHarnessRoot);
    };
    window.__runPalette = (cmdId) => {
      const item = registrations.find((r) => r.area === 'palette' && r.data && r.data.id === cmdId);
      if (!item) throw new Error('Unknown palette command: ' + cmdId);
      return item.data.run();
    };
    __mountRoot(document.getElementById('root'), renderHarnessRoot);
    window.__harnessReady = true;
  </script>
</body>
</html>
"""

# Minimal synchronous React + JSX-runtime + SDK harness for browser integration tests
_REACT_JS = """
let currentComponent = null;
let hookIndex = 0;
const states = new WeakMap();
let rootContainer = null;
let rootRenderFn = null;
let scheduled = false;

function getState(comp) {
  if (!states.has(comp)) states.set(comp, { hooks: [], cleanups: [] });
  return states.get(comp);
}

function scheduleRender() {
  if (scheduled) return;
  scheduled = true;
  queueMicrotask(() => {
    scheduled = false;
    if (rootContainer && rootRenderFn) {
      renderInto(rootContainer, rootRenderFn());
    }
  });
}

export function useState(init) {
  const st = getState(currentComponent);
  const idx = hookIndex++;
  if (!(idx in st.hooks)) {
    st.hooks[idx] = typeof init === 'function' ? init() : init;
  }
  const setVal = (next) => {
    const prev = st.hooks[idx];
    const val = typeof next === 'function' ? next(prev) : next;
    if (!Object.is(prev, val)) {
      st.hooks[idx] = val;
      scheduleRender();
    }
  };
  return [st.hooks[idx], setVal];
}

export function useRef(init) {
  const st = getState(currentComponent);
  const idx = hookIndex++;
  if (!(idx in st.hooks)) {
    st.hooks[idx] = { current: init };
  }
  return st.hooks[idx];
}

export function useCallback(fn, deps) {
  return useMemo(() => fn, deps);
}

export function useMemo(fn, deps) {
  const st = getState(currentComponent);
  const idx = hookIndex++;
  const prev = st.hooks[idx];
  const changed = !prev || !deps || deps.length !== prev.deps.length || deps.some((d, i) => !Object.is(d, prev.deps[i]));
  if (changed) {
    st.hooks[idx] = { value: fn(), deps: deps || [] };
  }
  return st.hooks[idx].value;
}

const pendingEffects = [];
export function useEffect(fn, deps) {
  const st = getState(currentComponent);
  const idx = hookIndex++;
  const prev = st.hooks[idx];
  const changed = !prev || !deps || deps.length !== prev.deps.length || deps.some((d, i) => !Object.is(d, prev.deps[i]));
  if (changed) {
    pendingEffects.push(() => {
      if (prev && typeof prev.cleanup === 'function') prev.cleanup();
      const cleanup = fn();
      st.hooks[idx] = { deps: deps || [], cleanup };
    });
  }
}

// Persistent single-instance state per component type for our single ImarkPane tree
const instanceTokens = new Map();
function evaluateVNode(vnode) {
  if (vnode === null || vnode === undefined || typeof vnode === 'boolean') return null;
  if (typeof vnode === 'string' || typeof vnode === 'number') return String(vnode);
  if (Array.isArray(vnode)) return vnode.map(evaluateVNode);
  if (typeof vnode.type === 'symbol') {
    return evaluateVNode(vnode.props?.children);
  }
  if (typeof vnode.type === 'function') {
    const key = vnode.type;
    if (!instanceTokens.has(key)) instanceTokens.set(key, {});
    const token = instanceTokens.get(key);
    const prevComp = currentComponent;
    const prevIdx = hookIndex;
    currentComponent = token;
    hookIndex = 0;
    const out = vnode.type(vnode.props || {});
    currentComponent = prevComp;
    hookIndex = prevIdx;
    return evaluateVNode(out);
  }
  const children = evaluateVNode(vnode.props?.children);
  return { tag: vnode.type, props: vnode.props || {}, key: vnode.key ?? vnode.props?.key ?? null, children };
}

// Reconcile DOM nodes preserving existing elements (especially iframe & focused inputs)
function patchDom(parent, nextTree) {
  const list = flatten(nextTree);
  const existing = [...parent.childNodes];
  for (let i = 0; i < list.length; i++) {
    const item = list[i];
    const cur = existing[i];
    if (typeof item === 'string') {
      if (cur && cur.nodeType === 3) {
        if (cur.nodeValue !== item) cur.nodeValue = item;
      } else {
        const tn = document.createTextNode(item);
        if (cur) parent.replaceChild(tn, cur);
        else parent.appendChild(tn);
      }
      continue;
    }
    let el = cur;
    const itemKey = item.key ?? null;
    const curKey = el && el.nodeType === 1 ? (el.__vnodeKey ?? null) : null;
    if (!el || el.nodeType !== 1 || el.tagName.toLowerCase() !== item.tag || curKey !== itemKey) {
      el = document.createElement(item.tag);
      el.__vnodeKey = itemKey;
      if (cur) parent.replaceChild(el, cur);
      else parent.appendChild(el);
    }
    applyProps(el, item.props);
    patchDom(el, item.children);
  }
  while (parent.childNodes.length > list.length) {
    parent.removeChild(parent.lastChild);
  }
}

function flatten(node, out = []) {
  if (node === null || node === undefined || typeof node === 'boolean') return out;
  if (Array.isArray(node)) {
    for (const c of node) flatten(c, out);
  } else {
    out.push(node);
  }
  return out;
}

const listenerMap = new WeakMap();
function applyProps(el, props) {
  if (props.ref && typeof props.ref === 'object') {
    props.ref.current = el;
  }
  if (!listenerMap.has(el)) listenerMap.set(el, {});
  const prevListeners = listenerMap.get(el);

  for (const [k, v] of Object.entries(props)) {
    if (k === 'children' || k === 'ref' || k === 'key') continue;
    if (k === 'style' && v && typeof v === 'object') {
      for (const [sk, sv] of Object.entries(v)) {
        el.style[sk] = sv == null ? '' : String(sv);
      }
      continue;
    }
    if (k.startsWith('on') && typeof v === 'function') {
      const ev = k.slice(2).toLowerCase();
      const targetEv = ev === 'change' && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') ? 'input' : ev;
      if (prevListeners[targetEv]) el.removeEventListener(targetEv, prevListeners[targetEv]);
      prevListeners[targetEv] = v;
      el.addEventListener(targetEv, v);
      continue;
    }
    if (k === 'value') {
      if (el.value !== (v ?? '')) el.value = v ?? '';
      continue;
    }
    if (k === 'disabled' || k === 'tabIndex') {
      el[k] = v;
      continue;
    }
    if (k === 'sandbox' && el.tagName === 'IFRAME') {
      if (el.getAttribute('sandbox') !== v) el.setAttribute('sandbox', v);
      continue;
    }
    if ((k === 'src' || k === 'srcdoc') && el.tagName === 'IFRAME') {
      if (el.getAttribute(k) !== v) el.setAttribute(k, v);
      continue;
    }
    if (v === false || v === null || v === undefined) {
      el.removeAttribute(k);
    } else if (v === true) {
      el.setAttribute(k, '');
    } else {
      el.setAttribute(k, String(v));
    }
  }
}

export function renderInto(container, vnode) {
  rootContainer = container;
  const tree = evaluateVNode(vnode);
  patchDom(container, tree);
  const effects = pendingEffects.splice(0, pendingEffects.length);
  for (const eff of effects) eff();
}

export function __mount(container, fn) {
  rootContainer = container;
  rootRenderFn = fn;
  renderInto(container, fn());
}

export function __unmount() {
  for (const token of instanceTokens.values()) {
    const st = states.get(token);
    if (st) {
      for (const h of st.hooks) {
        if (h && typeof h.cleanup === 'function') {
          h.cleanup();
          h.cleanup = null;
        }
      }
    }
  }
  instanceTokens.clear();
  if (rootContainer) rootContainer.innerHTML = '';
  rootContainer = null;
  rootRenderFn = null;
}
"""

_JSX_RUNTIME_JS = """
export const Fragment = Symbol('Fragment');
export function jsx(type, props, key) {
  return { type, props: props || {}, key: key ?? null };
}
export const jsxs = jsx;
"""

_SDK_JS = """
import { __mount, __unmount, useEffect, useState } from 'react';
import { jsx } from 'react/jsx-runtime';

export const PANES_AREA = 'panes';
export const PALETTE_AREA = 'palette';
export const TRANSCRIPT_DIRECTIVE_AREA = 'transcript.directives';
export const STATUSBAR_AREAS = { left: 'statusbar.left', right: 'statusbar.right' };

function makeAtom(initial) {
  let val = initial;
  const subs = new Set();
  return {
    get: () => val,
    set: (next) => { val = next; for (const fn of subs) fn(val); },
    subscribe: (fn) => { subs.add(fn); return () => subs.delete(fn); },
  };
}

const profileAtom = makeAtom('default');
const focusedProfileAtom = makeAtom('default');
const focusedSessionAtom = makeAtom(null);
const paneVisibleAtom = makeAtom(true);
let activationEpoch = 1;

window.__submittedPrompts = [];
window.__revealedPanes = [];
const __savedOpenSessions = (() => {
  try {
    const raw = window.sessionStorage.getItem('__imarkTestOpenSessions');
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
})();
window.__openSessions = new Set(
  Array.isArray(__savedOpenSessions) ? __savedOpenSessions : ['sess-1', 'sess-2']
);
window.__submitBehavior = { mode: 'ok' }; // 'ok' | 'fail' | 'throw'

export const host = {
  state: {
    profile: profileAtom,
    focusedSessionProfile: focusedProfileAtom,
    focusedSessionId: focusedSessionAtom,
  },
  composer: {
    submit: (sessionId, text) => {
      if (window.__submitBehavior.mode === 'throw') {
        throw new Error('Simulated composer submit error');
      }
      if (window.__submitBehavior.mode === 'fail') {
        return false;
      }
      if (sessionId !== null && !window.__openSessions.has(sessionId)) {
        return false;
      }
      window.__submittedPrompts.push({ sessionId, text });
      return true;
    },
  },
  revealPane: (paneId) => {
    window.__revealedPanes.push(paneId);
    paneVisibleAtom.set(true);
  },
  paneVisibility: (id) => (id === 'imark:reader' ? paneVisibleAtom : true),
};

export function useValue(atom) {
  const [val, setVal] = useState(() => atom.get());
  useEffect(() => atom.subscribe(setVal), [atom]);
  return val;
}

export function useTheme() {
  return { resolvedMode: 'light' };
}

export function gatewayActivationEpoch() {
  return activationEpoch;
}

export function SandboxedFrame({ src, title, sandbox, style, ref, onLoad }) {
  return jsx('iframe', {
    title,
    sandbox: sandbox || 'allow-scripts',
    src,
    loading: 'lazy',
    referrerPolicy: 'no-referrer',
    style,
    ref,
    onLoad,
  });
}

export function Button({ children, onClick, disabled, type, ...rest }) {
  return jsx('button', { type: type || 'button', onClick, disabled, ...rest, children });
}

export function Input({ value, onChange, ...rest }) {
  return jsx('input', { value, onChange, ...rest });
}

export function Textarea({ value, onChange, ...rest }) {
  return jsx('textarea', { value, onChange, ...rest });
}

export function Badge({ children, ...rest }) {
  return jsx('span', { ...rest, children });
}

export function StatusDot({ tone, ...rest }) {
  return jsx('span', { 'data-tone': tone, ...rest });
}

export function Codicon({ name }) {
  return jsx('span', { 'data-codicon': name });
}

export function EmptyState({ title, description }) {
  return jsx('div', { 'data-testid': 'empty-state', children: `${title}: ${description || ''}` });
}

export function ErrorState({ title, message }) {
  return jsx('div', { 'data-testid': 'error-state', children: `${title}: ${message || ''}` });
}

export function __setProfile(p) {
  profileAtom.set(p);
}

export function __setFocusedProfile(p) {
  focusedProfileAtom.set(p);
}

export function __setFocusedSession(sid) {
  focusedSessionAtom.set(sid);
}

export function __setPaneVisible(v) {
  paneVisibleAtom.set(v);
}

export function __setEpoch(n) {
  activationEpoch = n;
}

export function __mountRoot(container, fn) {
  __mount(container, fn);
}

export function __unmountRoot() {
  __unmount();
}

export function __emitEvent() {}
"""


class DesktopIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_ctx = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls.tmp_ctx.name)
        cls.hermes_home = cls.tmp / "hermes_home"
        cls.pending_dir = cls.tmp / "pending"
        cls.docs_dir = cls.tmp / "docs"
        cls.hermes_home.mkdir()
        cls.pending_dir.mkdir()
        cls.docs_dir.mkdir()

        cls.env_patcher = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(cls.hermes_home),
                "IMARK_PENDING_DIR": str(cls.pending_dir),
            },
        )
        cls.env_patcher.start()

        cls.blocked_reads: set[str] = set()
        cls.mock_fs = _make_mock_file_safety(cls.blocked_reads)
        cls.mock_storage = _make_mock_plugin_storage(cls.hermes_home)

        agent_pkg = types.ModuleType("agent")
        agent_pkg.file_safety = cls.mock_fs  # type: ignore[attr-defined]
        plugins_pkg = types.ModuleType("plugins")
        plugins_pkg.plugin_storage = cls.mock_storage  # type: ignore[attr-defined]

        cls.mod_patcher = patch.dict(
            sys.modules,
            {
                "agent": agent_pkg,
                "agent.file_safety": cls.mock_fs,
                "plugins": plugins_pkg,
                "plugins.plugin_storage": cls.mock_storage,
            },
        )
        cls.mod_patcher.start()

        cls.api_mod = _load_api_module()
        app = FastAPI()
        app.include_router(cls.api_mod.router, prefix="/api/plugins/imark")
        cls.client = TestClient(app)
        cls.api_lock = threading.Lock()
        cls.health_override: dict[str, object] | None = None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/harness.html":
                    self._send(200, "text/html; charset=utf-8", _HARNESS_HTML.encode("utf-8"))
                elif self.path == "/harness/react.js":
                    self._send(200, "application/javascript; charset=utf-8", _REACT_JS.encode("utf-8"))
                elif self.path == "/harness/jsx-runtime.js":
                    self._send(200, "application/javascript; charset=utf-8", _JSX_RUNTIME_JS.encode("utf-8"))
                elif self.path == "/harness/sdk.js":
                    self._send(200, "application/javascript; charset=utf-8", _SDK_JS.encode("utf-8"))
                elif self.path == "/desktop/plugin.js":
                    self._send(200, "application/javascript; charset=utf-8", PLUGIN_JS_PATH.read_bytes())
                elif self.path == "/api/plugins/imark/health" and cls.health_override is not None:
                    self._send(200, "application/json", json.dumps(cls.health_override).encode("utf-8"))
                elif self.path.startswith("/api/plugins/imark/"):
                    with cls.api_lock:
                        resp = cls.client.get(self.path)
                    self._send(resp.status_code, "application/json", resp.content)
                else:
                    self._send(404, "text/plain", b"Not Found")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                if self.path.startswith("/api/plugins/imark/"):
                    with cls.api_lock:
                        resp = cls.client.post(
                            self.path,
                            content=raw,
                            headers={"Content-Type": "application/json"},
                        )
                    self._send(resp.status_code, "application/json", resp.content)
                else:
                    self._send(404, "text/plain", b"Not Found")

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls.api_mod, "stop_review_watcher"):
            cls.api_mod.stop_review_watcher()
        cls.server.shutdown()
        cls.server.server_close()
        cls.mod_patcher.stop()
        cls.env_patcher.stop()
        cls.tmp_ctx.cleanup()

    def setUp(self) -> None:
        type(self).health_override = {"ok": True, "platform": "darwin", "appAvailable": False}
        self.blocked_reads.clear()
        reviews_json = self.hermes_home / "plugin-data" / "imark" / "reviews.json"
        if reviews_json.exists():
            reviews_json.unlink()

    def _open_doc(self, page, doc_path: Path) -> None:
        page.locator('input[aria-label="Markdown file path"]').fill(str(doc_path))
        page.get_by_role("button", name="Open").click()
        frame = page.frame_locator("iframe[sandbox='allow-scripts']")
        frame.locator("#content h1").wait_for(state="attached", timeout=10000)

    def test_end_to_end_guest_api_security_dirty_conflict_and_controls(self) -> None:
        img_path = self.docs_dir / "tiny.png"
        img_path.write_bytes(TINY_PNG_BYTES)

        doc_path = self.docs_dir / "plan.md"
        doc_path.write_text(
            "# Plan Title\n\n"
            "First paragraph with target phrase.\n\n"
            "- [ ] Task one\n\n"
            "![Tiny](tiny.png)\n",
            encoding="utf-8",
        )
        blocked_path = self.docs_dir / "secret.md"
        blocked_path.write_text("# Secret\n", encoding="utf-8")
        self.blocked_reads.add(str(blocked_path.resolve()))

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            console_errors: list[str] = []
            console_logs: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))
            page.on("console", lambda msg: console_logs.append(f"{msg.type}: {msg.text}"))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="networkidle")
            page.wait_for_function("() => window.__harnessReady === true")

            # Verify no-app state button on darwin
            try:
                self._open_doc(page, doc_path)
            except Exception as exc:
                frame_html = ""
                try:
                    frame_html = page.frame_locator("iframe[sandbox='allow-scripts']").locator("body").inner_html(timeout=1000)
                except Exception as fexc:
                    frame_html = f"<frame err: {fexc}>"
                raise AssertionError(f"open_doc failed: {exc}; errors={console_errors}; logs={console_logs}; msgs={page.evaluate('() => window.__postedMessages')}; frame_html={frame_html[:300]}") from exc
            no_app_btn = page.get_by_role("button", name="Imark.app unavailable")
            self.assertTrue(no_app_btn.is_disabled())

            # Verify SandboxedFrame attributes & real src=data:text/html;base64 (< 1 MiB, no srcdoc)
            iframe_el = page.locator("iframe[sandbox='allow-scripts']")
            src_attr = iframe_el.get_attribute("src") or ""
            self.assertTrue(src_attr.startswith("data:text/html;base64,"))
            self.assertLess(len(src_attr), 1024 * 1024)
            self.assertIsNone(iframe_el.get_attribute("srcdoc"))
            self.assertIn("Imark:", iframe_el.get_attribute("title") or "")

            # Verify hermes-guest-loaded is ignored without breaking anything
            page.evaluate(
                """() => {
                  const frame = document.querySelector('iframe');
                  // Simulate rogue source (window itself != frame.contentWindow)
                  window.postMessage({ type: 'commentInsert', quote: 'x', body: 'rogue', color: 'red', afterLine: 0, occurrence: 1, scope: 'block' }, '*');
                }"""
            )
            page.wait_for_timeout(150)
            self.assertNotIn("rogue", doc_path.read_text(encoding="utf-8"))

            # Sibling sandboxed rogue iframe carrying a valid current revision MUST be rejected by event.source === cw
            before_rogue_bytes = doc_path.read_bytes()
            stat_res = page.evaluate(
                """async (p) => {
                  const r = await fetch('/api/plugins/imark/doc/stat', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path: p }),
                  });
                  return r.json();
                }""",
                str(doc_path),
            )
            valid_rev = f"{stat_res['stamp']['size']}:{stat_res['stamp']['mtime_ns_str']}"
            page.evaluate(
                """(rev) => {
                  const rogue = document.createElement('iframe');
                  rogue.setAttribute('sandbox', 'allow-scripts');
                  rogue.setAttribute('data-testid', 'rogue-sibling-frame');
                  const html = `<!doctype html><html><body><script>
                    window.parent.postMessage({
                      type: 'commentInsert',
                      quote: 'Hello world',
                      body: 'ROGUE NOTE',
                      color: 'red',
                      afterLine: 2,
                      occurrence: 1,
                      scope: 'block',
                      revision: ${JSON.stringify(rev)}
                    }, '*');
                  <\\/script></body></html>`;
                  rogue.src = 'data:text/html;base64,' + btoa(html);
                  document.body.appendChild(rogue);
                }""",
                valid_rev,
            )
            page.wait_for_timeout(300)
            self.assertEqual(doc_path.read_bytes(), before_rogue_bytes)
            page.evaluate("() => document.querySelector('[data-testid=\"rogue-sibling-frame\"]')?.remove()")

            # Verify local image rendered inside guest iframe
            frame = page.frame_locator("iframe[sandbox='allow-scripts']")
            img_loaded = frame.locator("img").evaluate("img => img.complete && img.naturalWidth > 0 && img.src.startsWith('data:image/png;base64,')")
            self.assertTrue(img_loaded)

            # Toggle task checkbox in guest -> updates real file via /task/toggle
            frame.locator("input.task-list-item-checkbox").first.click()
            for _ in range(30):
                if "- [x] Task one" in doc_path.read_text(encoding="utf-8"):
                    break
                page.wait_for_timeout(100)
            self.assertIn(
                "- [x] Task one",
                doc_path.read_text(encoding="utf-8"),
                f"msgs={page.evaluate('() => window.__postedMessages')}, body={page.locator('body').inner_text()[:400]}",
            )

            # Insert a note via guest margin '+' popover with color 'amber'
            frame.locator(".block-plus").first.click()
            frame.locator(".cp-color[data-color='amber']").click()
            frame.locator(".cp-input").fill("Needs concrete timeline")
            frame.locator(".cp-submit").click()
            page.wait_for_timeout(400)
            updated_text = doc_path.read_text(encoding="utf-8")
            self.assertIn('color="amber"', updated_text)
            self.assertIn("Needs concrete timeline", updated_text)

            # Verify Notes badge updated and Resolve works from Notes drawer
            page.get_by_role("button", name="Notes 1").click()
            page.get_by_role("button", name="Resolve").click()
            page.wait_for_timeout(400)
            self.assertIn('resolved="', doc_path.read_text(encoding="utf-8"))

            # Show All & Outline & Find
            page.get_by_role("button", name="Show All (0)").click()
            page.get_by_role("button", name="Outline").click()
            self.assertTrue(page.get_by_test_id("imark-outline-drawer").is_visible())
            page.get_by_test_id("imark-outline-drawer").get_by_text("Plan Title").click()

            # Keyboard shortcut: Control+F opens find bar when host pane is focused, Escape closes it
            page.get_by_test_id("imark-pane").focus()
            page.keyboard.press("Control+f")
            self.assertTrue(page.get_by_test_id("imark-find-bar").is_visible())
            page.locator('input[aria-label="Find query"]').fill("target phrase")
            for _ in range(20):
                if "1/1" in page.get_by_test_id("imark-find-bar").inner_text():
                    break
                page.wait_for_timeout(100)
            self.assertIn(
                "1/1",
                page.get_by_test_id("imark-find-bar").inner_text(),
                f"msgs={page.evaluate('() => window.__postedMessages')}",
            )
            page.keyboard.press("Escape")
            self.assertEqual(page.get_by_test_id("imark-find-bar").count(), 0)

            # Undo reverts resolved note
            page.get_by_role("button", name="Undo").click()
            page.wait_for_timeout(300)
            self.assertNotIn('resolved="', doc_path.read_text(encoding="utf-8"))

            # Source editor (Pencil -> edit -> Eye -> Pencil preserves dirty draft! [Defect 3])
            page.get_by_role("button", name="Pencil source mode").click()
            editor = page.locator('textarea[aria-label="Markdown source editor"]')
            editor.fill("# Plan Title\n\nLocal dirty edit.\n")
            page.get_by_role("button", name="Eye reader mode").click()
            page.wait_for_timeout(150)
            page.get_by_role("button", name="Pencil source mode").click()
            self.assertIn("Local dirty edit.", editor.input_value())

            # Modify file on disk and emit plugin.imark.file.changed while sourceDirty is true
            doc_path.write_text("# Plan Title\n\nExternal disk edit.\n", encoding="utf-8")
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.changed', { path: p })""",
                str(doc_path),
            )
            page.wait_for_timeout(200)
            self.assertTrue(page.get_by_test_id("imark-deferred-banner").is_visible())
            self.assertIn("Local dirty edit.", editor.input_value())

            # Clicking Save now triggers 409 stale conflict, preserves draftSource, and has NO Save Over Latest [Defect 4]
            page.get_by_role("button", name="Save").click()
            page.wait_for_timeout(300)
            conflict = page.get_by_test_id("imark-stale-conflict")
            self.assertTrue(conflict.is_visible())
            self.assertEqual(conflict.get_by_role("button", name="Save Over Latest").count(), 0)
            conflict.get_by_role("button", name="Copy Draft").click()
            self.assertIn("Local dirty edit.", page.evaluate("() => window.__clipboard"))
            self.assertIn("Local dirty edit.", editor.input_value())

            # Reload from disk clears conflict and loads external edit
            page.get_by_role("button", name="Reload From Disk").click()
            page.wait_for_timeout(300)
            self.assertIn("External disk edit.", editor.input_value())

            # Switch back to Eye reader mode
            page.get_by_role("button", name="Eye reader mode").click()
            page.wait_for_timeout(200)

            # Focusing another session profile does NOT blank the active profile's pane [Defect 6]
            page.evaluate("() => window.__setFocusedProfile('leo')")
            page.wait_for_timeout(150)
            self.assertEqual(page.locator('input[aria-label="Markdown file path"]').input_value(), str(doc_path))
            self.assertEqual(page.get_by_test_id("empty-state").count(), 0)

            # Profile-scoped cache isolation: switch active profile to 'leo', verify empty state, switch back to 'default'
            page.evaluate("() => window.__setProfile('leo')")
            page.wait_for_timeout(200)
            self.assertTrue(page.get_by_test_id("empty-state").is_visible())
            page.evaluate("() => window.__setProfile('default')")
            page.wait_for_timeout(200)
            self.assertEqual(page.locator('input[aria-label="Markdown file path"]').input_value(), str(doc_path))

            # Blocked file state (403 safety_denied)
            page.locator('input[aria-label="Markdown file path"]').fill(str(blocked_path))
            page.get_by_role("button", name="Open").click()
            page.wait_for_timeout(300)
            self.assertIn("Access Blocked", page.get_by_test_id("error-state").inner_text())

            # Lifecycle cleanup: unmount + dispose removes all listeners and intervals [Defect 8c]
            before_counts = page.evaluate("() => window.__lifecycleCounts()")
            self.assertGreater(before_counts["timers"], 0)
            self.assertGreater(before_counts["domListeners"], 0)
            self.assertGreater(before_counts["eventListeners"], 0)
            page.evaluate("() => { window.__unmountRoot(); window.__disposePlugin(); }")
            after_counts = page.evaluate("() => window.__lifecycleCounts()")
            self.assertEqual(after_counts, {"timers": 0, "domListeners": 0, "eventListeners": 0})

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_guest_composer_dirty_deferral_stale_revision_and_edit_delete(self) -> None:
        doc_path = self.docs_dir / "notes_cycle.md"
        doc_path.write_text(
            "# Notes Cycle\n\n"
            "Target sentence for annotation.\n",
            encoding="utf-8",
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="networkidle")
            page.wait_for_function("() => window.__harnessReady === true")
            self._open_doc(page, doc_path)

            frame = page.frame_locator("iframe[sandbox='allow-scripts']")

            # Open guest composer via '+' button, type a draft (composer dirty = true)
            frame.locator("#content p").first.hover()
            frame.locator(".block-plus").first.click()
            frame.locator(".cp-input").fill("Draft before disk edit")
            page.wait_for_timeout(150)

            # External edit + plugin.imark.file.changed while guest composer is dirty -> deferred!
            doc_path.write_text(
                "# Notes Cycle\n\n"
                "Updated sentence from disk.\n\n"
                "Target sentence for annotation.\n",
                encoding="utf-8",
            )
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.changed', { path: p })""",
                str(doc_path),
            )
            page.wait_for_timeout(200)
            self.assertTrue(page.get_by_test_id("imark-deferred-banner").is_visible())

            # Deferred banner "Reload (note draft stays open)" while composer is dirty reloads once,
            # keeps composer dirty, and keeps subsequent external edits deferred!
            page.get_by_test_id("imark-deferred-banner").get_by_role("button", name="Reload (note draft stays open)").click()
            page.wait_for_timeout(300)
            self.assertEqual(page.get_by_test_id("imark-deferred-banner").count(), 0)
            self.assertIn("Updated sentence from disk.", frame.locator("#content").inner_text())
            self.assertEqual(frame.locator(".cp-input").input_value(), "Draft before disk edit")

            # Second external edit while composer is STILL open & dirty MUST stay deferred
            doc_path.write_text(
                "# Notes Cycle\n\n"
                "Second external update from disk.\n\n"
                "Target sentence for annotation.\n",
                encoding="utf-8",
            )
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.changed', { path: p })""",
                str(doc_path),
            )
            page.wait_for_timeout(200)
            self.assertTrue(page.get_by_test_id("imark-deferred-banner").is_visible())
            self.assertNotIn("Second external update from disk.", frame.locator("#content").inner_text())

            # Submitting the preserved composer (which captured the pre-reload revision) triggers recoverable stale conflict!
            frame.locator(".cp-submit").click()
            page.wait_for_timeout(300)
            conflict = page.get_by_test_id("imark-stale-conflict")
            self.assertTrue(conflict.is_visible())
            self.assertIn("Draft before disk edit", conflict.inner_text())
            self.assertNotIn("Draft before disk edit", doc_path.read_text(encoding="utf-8"))
            conflict.get_by_role("button", name="Reload From Disk").click()
            page.wait_for_timeout(300)

            # Now insert a fresh note on current revision, then edit and delete it via guest note card
            frame.locator("#content p").first.hover()
            frame.locator(".block-plus").first.click()
            frame.locator(".cp-color[data-color='blue']").click()
            frame.locator(".cp-input").fill("Initial blue note")
            frame.locator(".cp-submit").click()
            page.wait_for_timeout(400)
            self.assertIn("Initial blue note", doc_path.read_text(encoding="utf-8"))

            # Show All notes -> click Edit on note card -> update body
            page.get_by_role("button", name="Show All (1)").click()
            page.wait_for_timeout(200)
            frame.locator(".note-card button[title='Edit'], .note-card .note-edit").first.click()
            frame.locator(".cp-input").fill("Updated blue note")
            frame.locator(".cp-submit").click()
            page.wait_for_timeout(400)
            self.assertIn("Updated blue note", doc_path.read_text(encoding="utf-8"))

            # Delete note via guest note card -> removes note from file
            frame.locator(".note-card button[title='Delete'], .note-card .note-delete").first.click()
            page.wait_for_timeout(400)
            self.assertNotIn("Updated blue note", doc_path.read_text(encoding="utf-8"))

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_dirty_cross_file_switch_blocked_and_safe_polling(self) -> None:
        doc_a = self.docs_dir / "doc_a.md"
        doc_b = self.docs_dir / "doc_b.md"
        doc_a.write_text("# Doc A\n\nOriginal A.\n", encoding="utf-8")
        doc_b.write_text("# Doc B\n\nLine 2.\n\nLine 4 target.\n", encoding="utf-8")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="networkidle")
            page.wait_for_function("() => window.__harnessReady === true")
            self._open_doc(page, doc_a)

            # Edit doc_a in Source mode
            page.get_by_role("button", name="Pencil source mode").click()
            editor = page.locator('textarea[aria-label="Markdown source editor"]')
            editor.fill("# Doc A\n\nUnsaved edit in A.\n")

            # Incoming plugin.imark.file.opened for doc_b must NOT switch activePath or clobber doc_b [Defect 2]
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.opened', { path: p, line: 4 })""",
                str(doc_b),
            )
            page.wait_for_timeout(200)
            switch_banner = page.get_by_test_id("imark-pending-switch")
            self.assertTrue(switch_banner.is_visible())
            self.assertEqual(page.locator('input[aria-label="Markdown file path"]').input_value(), str(doc_a))

            # Keep editing -> stays on doc_a, doc_b untouched
            switch_banner.get_by_role("button", name="Keep editing").click()
            self.assertEqual(page.get_by_test_id("imark-pending-switch").count(), 0)
            self.assertEqual(doc_b.read_text(encoding="utf-8"), "# Doc B\n\nLine 2.\n\nLine 4 target.\n")

            # Trigger again and Discard & Open -> switches cleanly to doc_b
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.opened', { path: p, line: 4 })""",
                str(doc_b),
            )
            page.wait_for_timeout(200)
            page.get_by_test_id("imark-pending-switch").get_by_role("button", name="Discard & Open").click()
            page.wait_for_timeout(400)
            self.assertEqual(page.locator('input[aria-label="Markdown file path"]').input_value(), str(doc_b))
            self.assertEqual(doc_b.read_text(encoding="utf-8"), "# Doc B\n\nLine 2.\n\nLine 4 target.\n")

            # Verify polling uses /doc/stat (not /doc/read) when unchanged, and pauses when hidden [Defect 5]
            page.get_by_role("button", name="Eye reader mode").click()
            page.evaluate("() => { window.__apiCalls = []; }")
            page.wait_for_timeout(5300)
            calls_visible = page.evaluate("() => window.__apiCalls")
            self.assertIn("/doc/stat", calls_visible)
            self.assertNotIn("/doc/read", calls_visible)

            page.evaluate("() => { window.__setPaneVisible(false); window.__apiCalls = []; }")
            page.wait_for_timeout(5300)
            calls_hidden = page.evaluate("() => window.__apiCalls")
            self.assertEqual(calls_hidden, [])

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_epoch_profile_switch_undo_guard_and_dirty_draft_preservation(self) -> None:
        doc_path = self.docs_dir / "epoch_undo_profile.md"
        doc_path.write_text(
            "# Epoch And Drafts\n\n- [ ] Task alpha\n\nBody paragraph.\n",
            encoding="utf-8",
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="networkidle")
            page.wait_for_function("() => window.__harnessReady === true")
            self._open_doc(page, doc_path)

            frame = page.frame_locator("iframe[sandbox='allow-scripts']")

            # 1. Epoch bump on identical bundle keeps frame & controller alive past 15s bootstrap timeout
            page.evaluate("() => { window.__setEpoch(2); }")
            page.wait_for_timeout(16000)
            self.assertEqual(page.locator("text=Imark Renderer Unavailable").count(), 0)
            self.assertEqual(page.locator("text=Timed out waiting for sandboxed renderer bootstrap").count(), 0)

            doc_path.write_text(
                "# Epoch And Drafts\n\n- [ ] Task alpha\n\nExternal edit after epoch bump.\n",
                encoding="utf-8",
            )
            page.evaluate(
                """(p) => window.__emitPluginEvent('plugin.imark.file.changed', { path: p })""",
                str(doc_path),
            )
            page.wait_for_timeout(300)
            self.assertIn("External edit after epoch bump.", frame.locator("#content").inner_text())

            # 2. Undo is disabled while source draft is dirty (does not wipe draft or revert task)
            frame.locator("input.task-list-item-checkbox").first.click()
            for _ in range(30):
                if "- [x] Task alpha" in doc_path.read_text(encoding="utf-8"):
                    break
                page.wait_for_timeout(100)
            self.assertIn("- [x] Task alpha", doc_path.read_text(encoding="utf-8"))

            page.get_by_role("button", name="Pencil source mode").click()
            editor = page.locator('textarea[aria-label="Markdown source editor"]')
            draft_text = "# Epoch And Drafts\n\n- [x] Task alpha\n\nUnsaved user paragraph.\n"
            editor.fill(draft_text)
            page.wait_for_timeout(150)

            undo_btn = page.get_by_role("button", name="Undo")
            self.assertTrue(undo_btn.is_disabled())
            self.assertIn("- [x] Task alpha", doc_path.read_text(encoding="utf-8"))
            self.assertEqual(editor.input_value(), draft_text)

            # 3. Profile switch preserves dirty source draft (recoverable on new profile, restored on return)
            page.evaluate("() => { window.__setProfile('leo'); window.__setEpoch(3); }")
            page.wait_for_timeout(300)
            conflict = page.get_by_test_id("imark-stale-conflict")
            self.assertTrue(conflict.is_visible())
            self.assertIn("Unsaved user paragraph.", conflict.inner_text())
            self.assertTrue(conflict.get_by_role("button", name="Copy Draft").is_visible())
            self.assertNotIn("Unsaved user paragraph.", doc_path.read_text(encoding="utf-8"))

            page.evaluate("() => { window.__setProfile('default'); window.__setEpoch(4); }")
            page.wait_for_timeout(300)
            restored_editor = page.locator('textarea[aria-label="Markdown source editor"]')
            self.assertEqual(restored_editor.input_value(), draft_text)
            self.assertTrue(page.locator("text=Editing").is_visible())
            self.assertFalse(page.get_by_role("button", name="Save").is_disabled())
            self.assertNotIn("Unsaved user paragraph.", doc_path.read_text(encoding="utf-8"))

            # Discard source draft cleanly and verify Eye reader still works after profile round trip
            page.get_by_role("button", name="Discard").click()
            page.get_by_role("button", name="Eye reader mode").click()
            page.wait_for_timeout(300)
            self.assertIn("External edit after epoch bump.", frame.locator("#content").inner_text())

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_async_review_decision_buttons_parallel_sessions_and_duplicate_events(self) -> None:
        from core.comments import format_note
        from core.handshake import request_review

        doc_approve = self.tmp / "async_approve.md"
        doc_approve.write_text("# Async Approve\n\nReady to ship.\n", encoding="utf-8")
        req_approve = request_review(doc_approve, session_id="sess-1", profile="default", delivery_mode="async")

        doc_send_back = self.tmp / "async_sendback.md"
        orphan_note = format_note(
            quote="missing anchor",
            body="Orphan note body",
            author="reviewer",
            date="2026-11-26T12:00:00Z",
        )
        doc_send_back.write_text("# Async Send Back\n\nNeeds work.\n\n" + orphan_note + "\n", encoding="utf-8")
        req_send_back = request_review(doc_send_back, session_id="sess-1", profile="default", delivery_mode="async")

        doc_app = self.tmp / "async_app.md"
        doc_app.write_text("# App Decision\n\nBody.\n", encoding="utf-8")
        req_app = request_review(doc_app, session_id="sess-1", profile="default", delivery_mode="async")

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="domcontentloaded")
            page.wait_for_function("() => window.__harnessReady === true", timeout=10000)

            # Focus a DIFFERENT parallel chat session ('sess-2') while review belongs to 'sess-1'
            page.evaluate("() => { window.__openSessions = new Set(['sess-1', 'sess-2']); window.__setFocusedSession?.('sess-2'); }")

            # 1. Open approve doc -> Approve button visible -> click Approve -> routes to sess-1 and acks
            self._open_doc(page, doc_approve)
            approve_btn = page.get_by_test_id("imark-approve-btn")
            self.assertTrue(approve_btn.is_visible())
            approve_btn.click()
            page.wait_for_function("() => window.__submittedPrompts.length === 1", timeout=5000)
            submitted_1 = page.evaluate("() => window.__submittedPrompts[0]")
            self.assertEqual(submitted_1["sessionId"], "sess-1")
            self.assertIn("APPROVED", submitted_1["text"])
            page.wait_for_timeout(150)
            self.assertFalse(req_approve.pending_file.exists())
            self.assertFalse(req_approve.decision_file.exists())

            # 2. Open send-back doc -> click Send Back -> 6-step feedback with orphan warning routed to sess-1
            self._open_doc(page, doc_send_back)
            send_back_btn = page.get_by_test_id("imark-send-back-btn")
            self.assertTrue(send_back_btn.is_visible())
            send_back_btn.click()
            page.wait_for_function("() => window.__submittedPrompts.length === 2", timeout=5000)
            submitted_2 = page.evaluate("() => window.__submittedPrompts[1]")
            self.assertEqual(submitted_2["sessionId"], "sess-1")
            self.assertIn("THE REVIEWER DID NOT APPROVE THIS", submitted_2["text"])
            self.assertIn("Orphan note body", submitted_2["text"])
            self.assertIn("orphan", submitted_2["text"].lower())
            page.wait_for_timeout(150)
            self.assertFalse(req_send_back.pending_file.exists())

            # 3. Wrong profile review.decided event is ignored; duplicate notifications submit once
            page.evaluate(
                """() => {
                    window.__emitPluginEvent('plugin.imark.review.decided', {
                        nonce: 'deadbeef1234',
                        profile: 'other-profile',
                        sessionId: 'sess-1',
                        formattedPrompt: 'SHOULD_NOT_SEND',
                        deliveryState: 'decided'
                    });
                }"""
            )
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 2)

            # Simulated Imark.app writes .decision.json; backend /review/pending detects and emits
            req_app.decision_file.write_text(
                json.dumps({"decision": "approve", "at": "2026-11-26T12:15:00Z"}),
                encoding="utf-8",
            )
            pending_res = page.evaluate("async () => (await fetch('/api/plugins/imark/review/pending')).json()")
            app_item = next(r for r in pending_res["reviews"] if r["nonce"] == req_app.nonce)
            page.evaluate(
                """(item) => {
                    window.__emitPluginEvent('plugin.imark.review.decided', item);
                    window.__emitPluginEvent('plugin.imark.review.decided', item);
                }""",
                app_item,
            )
            page.wait_for_function("() => window.__submittedPrompts.length === 3", timeout=5000)
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 3)
            self.assertFalse(req_app.pending_file.exists())

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_submit_failure_retry_ack_ambiguity_reload_and_directive_palette_statusbar(self) -> None:
        from core.handshake import request_review

        doc = self.tmp / "retry_ambig.md"
        doc.write_text("# Retry And Ambiguity\n\nLine two.\n\nLine three.\n", encoding="utf-8")
        req1 = request_review(doc, session_id="sess-closed", profile="default", delivery_mode="async")

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="domcontentloaded")
            page.wait_for_function("() => window.__harnessReady === true", timeout=10000)

            # Statusbar initially idle
            statusbar = page.get_by_test_id("imark-statusbar")
            self.assertTrue(statusbar.is_visible())

            # 1. Submit failure when target session 'sess-closed' is not open -> preserves pending + shows Retry
            self._open_doc(page, doc)
            self.assertIn("Review pending", statusbar.inner_text())
            page.get_by_test_id("imark-approve-btn").click()
            banner = page.get_by_test_id("imark-delivery-banner")
            banner.wait_for(state="visible", timeout=5000)
            self.assertIn("sess-closed", banner.inner_text())
            self.assertIn("Retry delivery", statusbar.inner_text())
            self.assertTrue(req1.pending_file.exists())
            self.assertTrue(req1.decision_file.exists())

            # Open 'sess-closed' and click Retry -> submits and acknowledges
            page.evaluate("() => { window.__openSessions.add('sess-closed'); }")
            page.get_by_test_id("imark-delivery-retry-btn").click()
            page.wait_for_function("() => window.__submittedPrompts.length === 1", timeout=5000)
            page.wait_for_timeout(200)
            self.assertFalse(req1.pending_file.exists())

            # 2. Ack failure -> ambiguous state persists across reload WITHOUT auto-resubmit
            req2 = request_review(doc, session_id="sess-1", profile="default", delivery_mode="async")
            page.route(
                "**/api/plugins/imark/review/acknowledge",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "error": "ack_down", "message": "Simulated ack 500"}),
                ),
            )
            self._open_doc(page, doc)
            page.get_by_test_id("imark-approve-btn").click()
            page.get_by_test_id("imark-delivery-ack-btn").wait_for(state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 2)

            # Reload page: /review/pending recovers decided review, MUST NOT auto-resubmit!
            page.unroute("**/api/plugins/imark/review/acknowledge")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => window.__harnessReady === true", timeout=10000)
            page.get_by_test_id("imark-delivery-ack-btn").wait_for(state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)

            # Click Acknowledge Only -> clears pending without double-submitting
            page.get_by_test_id("imark-delivery-ack-btn").click()
            page.wait_for_timeout(250)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertFalse(req2.pending_file.exists())

            # 3. Directive card (invalid renders nothing; valid opens reader & mocked /app/open)
            page.evaluate("() => window.__mountDirective({ file: '../escape.md' })")
            page.wait_for_timeout(100)
            self.assertEqual(page.get_by_test_id("imark-directive-card").count(), 0)

            doc_dir = self.tmp / "directive_target.md"
            doc_dir.write_text("# Directive Doc\n\nParagraph.\n", encoding="utf-8")
            page.evaluate(
                "(file) => window.__mountDirective({ file, line: '2', title: 'Spec Card' })",
                str(doc_dir),
            )
            card = page.get_by_test_id("imark-directive-card")
            self.assertTrue(card.is_visible())
            self.assertIn("Spec Card", card.inner_text())

            page.route(
                "**/api/plugins/imark/app/open",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "opened": True, "target": "app"}),
                ),
            )
            page.get_by_test_id("imark-directive-open-app").click()
            page.get_by_test_id("imark-directive-open-reader").click()
            frame = page.frame_locator("iframe[sandbox='allow-scripts']")
            frame.locator("#content h1", has_text="Directive Doc").wait_for(state="visible", timeout=10000)
            self.assertIn("Directive Doc", frame.locator("#content h1").inner_text())

            # 4. Palette command + Statusbar click reveal pane
            before_reveals = page.evaluate("() => window.__revealedPanes.length")
            page.evaluate("() => window.__runPalette('imark.openReader')")
            page.get_by_test_id("imark-statusbar").click()
            after_reveals = page.evaluate("() => window.__revealedPanes.length")
            self.assertGreaterEqual(after_reveals, before_reveals + 2)

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()

    def test_delivery_safety_null_session_tool_mode_reconcile_dismiss_and_already_decided(self) -> None:
        from core.handshake import acknowledge_decision, consume_decision, request_review

        # 1. Null session_id must NEVER submit to focused chat; shows banner without Retry
        doc_null = self.tmp / "null_session.md"
        doc_null.write_text("# Null Session\n\nBody.\n", encoding="utf-8")
        req_null = request_review(doc_null, session_id=None, profile="default", delivery_mode="async")

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="domcontentloaded")
            page.wait_for_function("() => window.__harnessReady === true", timeout=10000)
            page.evaluate("() => { window.__openSessions = new Set(['desk-focused']); window.__setFocusedSession?.('desk-focused'); }")

            self._open_doc(page, doc_null)
            page.get_by_test_id("imark-approve-btn").click()
            banner = page.get_by_test_id("imark-delivery-banner")
            banner.wait_for(state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertEqual(page.get_by_test_id("imark-delivery-retry-btn").count(), 0)
            self.assertTrue(page.get_by_test_id("imark-delivery-copy-btn").is_visible())
            self.assertTrue(page.get_by_test_id("imark-delivery-ack-btn").is_visible())
            self.assertTrue(page.get_by_test_id("imark-delivery-dismiss-btn").is_visible())
            page.get_by_test_id("imark-delivery-ack-btn").click()
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertFalse(req_null.pending_file.exists())

            # 2. Blocking / tool delivery_mode must NEVER auto-submit or show Retry banner
            doc_tool = self.tmp / "tool_mode.md"
            doc_tool.write_text("# Tool Mode\n\nBody.\n", encoding="utf-8")
            req_tool = request_review(doc_tool, session_id="desk-focused", profile="default", delivery_mode="tool")
            self._open_doc(page, doc_tool)
            page.get_by_test_id("imark-approve-btn").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertEqual(page.get_by_test_id("imark-delivery-banner").count(), 0)
            dec_tool = consume_decision(req_tool)
            self.assertIsNotNone(dec_tool)
            assert dec_tool is not None
            self.assertTrue(dec_tool.approved)
            self.assertTrue(acknowledge_decision(req_tool))

            # 3. Stale submit_failed reconciles when server acknowledges, and Retry refuses
            doc_stale = self.tmp / "stale_failed.md"
            doc_stale.write_text("# Stale Failed\n\nBody.\n", encoding="utf-8")
            req_stale = request_review(doc_stale, session_id="sess-closed-2", profile="default", delivery_mode="async")
            self._open_doc(page, doc_stale)
            page.get_by_test_id("imark-approve-btn").click()
            banner.wait_for(state="visible", timeout=5000)
            self.assertTrue(page.get_by_test_id("imark-delivery-dismiss-btn").is_visible())

            # External tool/process consumes and acknowledges on server, then user opens chat & clicks Retry
            dec_stale = consume_decision(req_stale)
            self.assertIsNotNone(dec_stale)
            self.assertTrue(acknowledge_decision(req_stale))
            page.evaluate("() => { window.__openSessions.add('sess-closed-2'); }")
            page.get_by_test_id("imark-delivery-retry-btn").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertEqual(page.get_by_test_id("imark-delivery-banner").count(), 0)

            # 4. submit_failed Dismiss button hides banner without submitting
            doc_dismiss = self.tmp / "dismiss_failed.md"
            doc_dismiss.write_text("# Dismiss Failed\n\nBody.\n", encoding="utf-8")
            req_dismiss = request_review(doc_dismiss, session_id="sess-closed-3", profile="default", delivery_mode="async")
            self._open_doc(page, doc_dismiss)
            page.get_by_test_id("imark-approve-btn").click()
            banner.wait_for(state="visible", timeout=5000)
            page.get_by_test_id("imark-delivery-dismiss-btn").click()
            page.wait_for_timeout(150)
            self.assertEqual(page.get_by_test_id("imark-delivery-banner").count(), 0)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 0)
            self.assertTrue(req_dismiss.pending_file.exists())
            self.assertIsNotNone(consume_decision(req_dismiss))
            self.assertTrue(acknowledge_decision(req_dismiss))

            # 5. Repeated decide (alreadyDecided: true) on a second runtime/page must NOT auto-submit
            doc_twice2 = self.tmp / "decide_twice2.md"
            doc_twice2.write_text("# Decide Twice 2\n\nBody.\n", encoding="utf-8")
            req_twice2 = request_review(doc_twice2, session_id="sess-twice", profile="default", delivery_mode="async")

            page2 = browser.new_page()
            page2.on("pageerror", lambda err: console_errors.append(str(err)))
            page2.goto(f"http://127.0.0.1:{self.port}/harness.html", wait_until="domcontentloaded")
            page2.wait_for_function("() => window.__harnessReady === true", timeout=10000)
            page2.evaluate("() => { window.__openSessions = new Set(['sess-twice']); }")
            self._open_doc(page2, doc_twice2)
            page2.get_by_test_id("imark-approve-btn").wait_for(state="visible", timeout=5000)

            # Decide externally via API first (returns alreadyDecided: false)
            decide_res = page2.evaluate(
                """async (nonce) => {
                    const r = await fetch('/api/plugins/imark/review/decide', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ nonce, decision: 'approve', sessionId: 'sess-twice', profile: 'default' })
                    });
                    return r.json();
                }""",
                req_twice2.nonce,
            )
            self.assertTrue(decide_res["ok"])
            self.assertFalse(decide_res["alreadyDecided"])

            # Now page2 clicks Approve while it still sees the review as pending -> server returns alreadyDecided:true -> NO auto-submit!
            before_count = page2.evaluate("() => window.__submittedPrompts.length")
            page2.get_by_test_id("imark-approve-btn").click()
            page2.wait_for_timeout(250)
            after_count = page2.evaluate("() => window.__submittedPrompts.length")
            self.assertEqual(after_count, before_count, "alreadyDecided=true must not auto-submit")
            self.assertTrue(
                page2.get_by_test_id("imark-delivery-banner")
                .filter(has_text="already decided")
                .is_visible()
            )
            page2.close()
            self.assertIsNotNone(consume_decision(req_twice2))
            self.assertTrue(acknowledge_decision(req_twice2))

            # 6. Auto-reconcile on poll (no click): external ack clears stale submit_failed banner
            doc_poll_rec = self.tmp / "poll_reconcile.md"
            doc_poll_rec.write_text("# Poll Reconcile\n\nBody.\n", encoding="utf-8")
            req_poll_rec = request_review(
                doc_poll_rec, session_id="sess-closed-poll", profile="default", delivery_mode="async"
            )
            self._open_doc(page, doc_poll_rec)
            page.get_by_test_id("imark-approve-btn").click()
            poll_banner = page.get_by_test_id("imark-delivery-banner").filter(has_text="sess-closed-poll")
            poll_banner.wait_for(state="visible", timeout=5000)
            dec_poll = consume_decision(req_poll_rec)
            self.assertIsNotNone(dec_poll)
            self.assertTrue(acknowledge_decision(req_poll_rec))
            poll_banner.wait_for(state="detached", timeout=8000)

            # 7. Ack fails -> Dismiss -> reload with same storage -> banner returns, NO second submit
            doc_ambig = self.tmp / "ambig_dismiss_reload.md"
            doc_ambig.write_text("# Ambig Dismiss\n\nBody.\n", encoding="utf-8")
            req_ambig = request_review(
                doc_ambig, session_id="desk-focused", profile="default", delivery_mode="async"
            )
            page.route(
                "**/api/plugins/imark/review/acknowledge",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "error": "ack_down", "message": "Simulated ack 500"}),
                ),
            )
            self._open_doc(page, doc_ambig)
            page.get_by_test_id("imark-approve-btn").click()
            banner.wait_for(state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 1)
            page.get_by_test_id("imark-delivery-dismiss-btn").click()
            page.wait_for_timeout(150)
            self.assertEqual(page.get_by_test_id("imark-delivery-banner").count(), 0)

            page.unroute("**/api/plugins/imark/review/acknowledge")
            page.evaluate(
                "() => { window.sessionStorage.setItem('__imarkTestOpenSessions', JSON.stringify(['desk-focused'])); }"
            )
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => window.__harnessReady === true", timeout=10000)
            banner.wait_for(state="visible", timeout=5000)
            page.wait_for_timeout(5300)
            self.assertEqual(
                page.evaluate("() => window.__submittedPrompts.length"),
                0,
                "Dismissed ambiguous delivery must not auto-resubmit after reload",
            )
            banner_text = banner.inner_text()
            self.assertIn("previously dismissed or may have already been submitted", banner_text)
            self.assertNotIn("could not deliver", banner_text.lower())
            page.get_by_test_id("imark-delivery-ack-btn").wait_for(state="visible", timeout=5000)
            page.get_by_test_id("imark-delivery-ack-btn").click()
            ack_deadline = time.monotonic() + 3.0
            while req_ambig.pending_file.exists() and time.monotonic() < ack_deadline:
                page.wait_for_timeout(50)
            self.assertFalse(req_ambig.pending_file.exists())
            page.evaluate("() => { window.sessionStorage.removeItem('__imarkTestOpenSessions'); }")

            # 8. Wait deadline expiry: expired Desktop 'tool' -> 1 submit; live Desktop 'tool' -> 0; expired CLI 'tool' -> 0
            page.evaluate("() => { window.__openSessions = new Set(['desk-focused', 'sess-exp-desk', 'sess-live-desk', 'sess-exp-cli']); }")
            now_ts = time.time()

            doc_exp_desk = self.tmp / "expired_desktop_tool.md"
            doc_exp_desk.write_text("# Expired Desktop Tool\n\nBody.\n", encoding="utf-8")
            req_exp_desk = request_review(
                doc_exp_desk,
                session_id="sess-exp-desk",
                profile="default",
                delivery_mode="tool",
                surface="desktop",
                wait_deadline=now_ts - 10.0,
            )
            self._open_doc(page, doc_exp_desk)
            page.get_by_test_id("imark-approve-btn").click()
            page.wait_for_function("() => window.__submittedPrompts.length === 1", timeout=5000)
            exp_deadline = time.monotonic() + 3.0
            while req_exp_desk.pending_file.exists() and time.monotonic() < exp_deadline:
                page.wait_for_timeout(50)
            self.assertFalse(req_exp_desk.pending_file.exists())

            doc_live_desk = self.tmp / "live_desktop_tool.md"
            doc_live_desk.write_text("# Live Desktop Tool\n\nBody.\n", encoding="utf-8")
            req_live_desk = request_review(
                doc_live_desk,
                session_id="sess-live-desk",
                profile="default",
                delivery_mode="tool",
                surface="desktop",
                wait_deadline=now_ts + 120.0,
            )
            self._open_doc(page, doc_live_desk)
            page.get_by_test_id("imark-approve-btn").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 1)
            self.assertIsNotNone(consume_decision(req_live_desk))
            self.assertTrue(acknowledge_decision(req_live_desk))

            doc_exp_cli = self.tmp / "expired_cli_tool.md"
            doc_exp_cli.write_text("# Expired CLI Tool\n\nBody.\n", encoding="utf-8")
            req_exp_cli = request_review(
                doc_exp_cli,
                session_id="sess-exp-cli",
                profile="default",
                delivery_mode="tool",
                surface="cli",
                wait_deadline=now_ts - 10.0,
            )
            self._open_doc(page, doc_exp_cli)
            page.get_by_test_id("imark-approve-btn").click()
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__submittedPrompts.length"), 1)
            self.assertIsNotNone(consume_decision(req_exp_cli))
            self.assertTrue(acknowledge_decision(req_exp_cli))

            self.assertEqual(console_errors, [], f"Unexpected page errors: {console_errors}")
            browser.close()


if __name__ == "__main__":
    unittest.main()
