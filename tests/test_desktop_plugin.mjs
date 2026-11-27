import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..')
const PLUGIN_PATH = path.join(REPO_ROOT, 'desktop', 'plugin.js')

const pluginSource = fs.readFileSync(PLUGIN_PATH, 'utf8')

function loadPluginExports() {
  // Rewrite ESM imports of @hermes/plugin-sdk, react, react/jsx-runtime to a mock harness
  // so we can execute desktop/plugin.js directly under Node without external packages.
  const allowedSpecifiers = new Set(['@hermes/plugin-sdk', 'react', 'react/jsx-runtime'])
  const importRegex = /^\s*import\s+[\s\S]*?\s+from\s+['"]([^'"]+)['"]\s*;?$/gm
  const foundSpecifiers = []
  for (const m of pluginSource.matchAll(importRegex)) {
    foundSpecifiers.push(m[1])
  }
  for (const spec of foundSpecifiers) {
    assert.ok(allowedSpecifiers.has(spec), `Disallowed import specifier: ${spec}`)
  }

  let transformed = pluginSource
    .replace(
      /import\s*\{([\s\S]*?)\}\s*from\s*['"]@hermes\/plugin-sdk['"]/,
      'const {$1} = globalThis.__SDK_MOCK__',
    )
    .replace(
      /import\s*\{([\s\S]*?)\}\s*from\s*['"]react['"]/,
      'const {$1} = globalThis.__REACT_MOCK__',
    )
    .replace(
      /import\s*\{([\s\S]*?)\}\s*from\s*['"]react\/jsx-runtime['"]/,
      'const {$1} = globalThis.__JSX_MOCK__',
    )
    .replace(/export\s+default\s+imarkPlugin\s*;?/, 'globalThis.__EXPORTS__.default = imarkPlugin;')
    .replace(/export\s+(const|function)\s+([A-Za-z0-9_]+)/g, '$1 $2')

  const exportedNames = [
    'PLUGIN_ID',
    'PANE_ID',
    'POLL_INTERVAL_MS',
    'BOOTSTRAP_PROTOCOL',
    'MAX_BOOTSTRAP_URL_CHARS',
    'buildRevision',
    'isSameStamp',
    'isSafeExternalUrl',
    'isSafeRelativeRef',
    'resolveRelativeDocPath',
    'validateGuestMessage',
    'toBootstrapDataUrl',
    'validateBootstrapBundle',
    'createBootstrapController',
    'validateImarkDirectiveAttrs',
    'createImarkRuntime',
    'ImarkDirectiveCard',
    'ImarkStatusIndicator',
    'ImarkPane',
  ]
  transformed += `\n;Object.assign(globalThis.__EXPORTS__, { ${exportedNames.join(', ')} });`

  const exportsObj = {}
  const noop = () => {}
  const context = vm.createContext({
    TextEncoder,
    btoa,
    URL,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Date,
    RegExp,
    Error,
    Math,
    setTimeout,
    clearTimeout,
    crypto: globalThis.crypto,
    __EXPORTS__: exportsObj,
    __SDK_MOCK__: {
      Badge: 'Badge',
      Button: 'Button',
      Codicon: 'Codicon',
      EmptyState: 'EmptyState',
      ErrorState: 'ErrorState',
      Input: 'Input',
      PALETTE_AREA: 'palette',
      PANES_AREA: 'panes',
      STATUSBAR_AREAS: { left: 'statusbar.left', right: 'statusbar.right' },
      SandboxedFrame: 'SandboxedFrame',
      StatusDot: 'StatusDot',
      TRANSCRIPT_DIRECTIVE_AREA: 'transcript.directives',
      Textarea: 'Textarea',
      gatewayActivationEpoch: () => 1,
      host: { state: {} },
      useTheme: () => ({ resolvedMode: 'light' }),
      useValue: () => null,
    },
    __REACT_MOCK__: {
      useCallback: (fn) => fn,
      useEffect: noop,
      useMemo: (fn) => fn(),
      useRef: (v) => ({ current: v }),
      useState: (v) => [typeof v === 'function' ? v() : v, noop],
    },
    __JSX_MOCK__: {
      Fragment: 'Fragment',
      jsx: (type, props) => ({ type, props }),
      jsxs: (type, props) => ({ type, props }),
    },
  })

  vm.runInContext(transformed, context, { filename: PLUGIN_PATH })
  return exportsObj
}

const mod = loadPluginExports()

test('static checks: imports, no raw webview, no hardcoded colors, uses --ui-* tokens', () => {
  const staticImports = [...pluginSource.matchAll(/from\s+['"]([^'"]+)['"]/g)].map((m) => m[1])
  assert.deepEqual(
    staticImports.sort(),
    ['@hermes/plugin-sdk', 'react', 'react/jsx-runtime'],
    'Must import only @hermes/plugin-sdk, react, react/jsx-runtime',
  )
  assert.equal(/\bimport\s*\(/.test(pluginSource), false, 'Must not use dynamic import()')
  assert.equal(/<webview\b/i.test(pluginSource), false, 'Must not contain raw <webview>')
  assert.equal(/['"`]webview['"`]/i.test(pluginSource), false, 'Must not reference webview element')
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(pluginSource), false, 'Must not hardcode hex colors')
  assert.equal(/\brgba?\s*\(/i.test(pluginSource), false, 'Must not hardcode rgb() colors')
  assert.equal(/\bhsla?\s*\(/i.test(pluginSource), false, 'Must not hardcode hsl() colors')
  assert.ok(pluginSource.includes('var(--ui-'), 'Must use --ui-* CSS tokens')
  assert.ok(pluginSource.includes('SandboxedFrame'), 'Must use SandboxedFrame')
  assert.ok(pluginSource.includes('PANES_AREA'), 'Must register in PANES_AREA')
})

test('plugin registration: registers PANES_AREA, TRANSCRIPT_DIRECTIVE_AREA, STATUSBAR_AREAS, PALETTE_AREA and cleans up on dispose', () => {
  const registrations = []
  const disposers = []
  const ctx = {
    register(entry) {
      registrations.push(entry)
      return () => {}
    },
    onDispose(fn) {
      disposers.push(fn)
    },
  }
  assert.equal(mod.default.id, 'imark')
  mod.default.register(ctx)
  const pane = registrations.find((r) => r.area === 'panes')
  assert.ok(pane, 'Must register PANES_AREA')
  assert.equal(pane.data.placement, 'right')
  assert.equal(pane.data.width, '540px')
  assert.equal(typeof pane.render, 'function')

  const directive = registrations.find((r) => r.area === 'transcript.directives')
  assert.ok(directive, 'Must register TRANSCRIPT_DIRECTIVE_AREA')
  assert.equal(directive.data.name, 'imark')
  assert.equal(typeof directive.data.render, 'function')

  const statusbar = registrations.find((r) => r.area === 'statusbar.right')
  assert.ok(statusbar, 'Must register STATUSBAR_AREAS.right')
  assert.equal(typeof statusbar.render, 'function')

  const paletteItems = registrations.filter((r) => r.area === 'palette')
  assert.ok(paletteItems.length >= 2, 'Must register PALETTE_AREA commands')
  assert.ok(paletteItems.some((p) => p.data.id === 'imark.openReader'))

  assert.equal(disposers.length, 1)
  disposers[0]()
})

test('validateImarkDirectiveAttrs: validates file/line/title and rejects untrusted/garbage attrs', () => {
  const validAbs = structuredClone(
    mod.validateImarkDirectiveAttrs({ file: '/abs/docs/PLAN.md', line: '42', title: 'Implementation Plan' }),
  )
  assert.deepEqual(validAbs, {
    ok: true,
    file: '/abs/docs/PLAN.md',
    line: 42,
    title: 'Implementation Plan',
  })

  const validHome = structuredClone(
    mod.validateImarkDirectiveAttrs({ file: '~/docs/PLAN.md' }),
  )
  assert.deepEqual(validHome, {
    ok: true,
    file: '~/docs/PLAN.md',
    line: null,
    title: '',
  })

  for (const bad of [
    null,
    {},
    { file: '' },
    { file: 'PLAN.md' },
    { file: 'docs/PLAN.md' },
    { file: './PLAN.md' },
    { file: '~other/PLAN.md' },
    { file: '/abs/README.txt' },
    { file: '/abs/../secret.md' },
    { file: 'https://evil.com/plan.md' },
    { file: 'javascript:alert(1).md' },
    { file: '\\\\server\\share\\plan.md' },
    { file: '/abs/plan.md', line: '0' },
    { file: '/abs/plan.md', line: 'abc' },
    { file: '/abs/plan\x00.md' },
  ]) {
    assert.equal(mod.validateImarkDirectiveAttrs(bad).ok, false)
  }
})

test('validateGuestMessage: accepts valid Guest -> Host messages and ignores hermes-guest-loaded', () => {
  assert.deepEqual(structuredClone(mod.validateGuestMessage({ type: 'ready' })), {
    ok: true,
    msg: { type: 'ready' },
  })
  assert.deepEqual(structuredClone(mod.validateGuestMessage({ type: 'hermes-guest-loaded' })), {
    ok: true,
    ignore: true,
    msg: { type: 'hermes-guest-loaded' },
  })
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentInsert',
      quote: 'hello',
      body: 'world',
      color: 'amber',
      afterLine: 3,
      occurrence: 1,
      scope: 'block',
      revision: '12:34',
    }).ok,
    true,
  )
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentUpdate',
      start: 2,
      end: 4,
      body: 'edited',
      color: 'blue',
      revision: '12:34',
    }).ok,
    true,
  )
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentRemove',
      start: 2,
      end: 4,
      revision: null,
    }).ok,
    true,
  )
  assert.equal(mod.validateGuestMessage({ type: 'task', line: 0, checked: true, revision: 'r1' }).ok, true)
  assert.equal(mod.validateGuestMessage({ type: 'composer', open: true, dirty: false }).ok, true)
  assert.equal(mod.validateGuestMessage({ type: 'openExternal', url: 'https://example.com/a' }).ok, true)
  assert.equal(mod.validateGuestMessage({ type: 'openExternal', url: 'mailto:a@example.com' }).ok, true)
  assert.equal(mod.validateGuestMessage({ type: 'openLocal', path: 'sub/doc.md', anchor: 'sec' }).ok, true)
  assert.equal(mod.validateGuestMessage({ type: 'openWiki', target: 'notes/plan' }).ok, true)
})

test('validateGuestMessage: rejects rogue/malformed/out-of-bounds payloads', () => {
  assert.equal(mod.validateGuestMessage(null).ok, false)
  assert.equal(mod.validateGuestMessage([]).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'execShell' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'restCall', route: '/etc/passwd' }).ok, false)
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentInsert',
      quote: 'q',
      body: 'b',
      color: 'purple',
      afterLine: 0,
      occurrence: 1,
      scope: 'block',
    }).ok,
    false,
  )
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentInsert',
      quote: 'q',
      body: 'b',
      color: 'red',
      afterLine: -1,
      occurrence: 1,
      scope: 'block',
    }).ok,
    false,
  )
  assert.equal(
    mod.validateGuestMessage({
      type: 'commentUpdate',
      start: 5,
      end: 2,
      body: 'b',
      color: 'green',
    }).ok,
    false,
  )
  assert.equal(
    mod.validateGuestMessage({
      type: 'task',
      line: 1,
      checked: true,
      revision: 'x'.repeat(129),
    }).ok,
    false,
  )
  assert.equal(mod.validateGuestMessage({ type: 'openExternal', url: 'javascript:alert(1)' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'openExternal', url: 'file:///etc/passwd' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'openLocal', path: '/etc/passwd' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'openLocal', path: '~/.ssh/id_rsa' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'openLocal', path: 'http://evil.com/a.md' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'openLocal', path: 'a\0b.md' }).ok, false)
  assert.equal(mod.validateGuestMessage({ type: 'scrolled', y: Number.NaN }).ok, false)
})

test('resolveRelativeDocPath & helpers: safe relative resolution and revision', () => {
  assert.equal(
    mod.resolveRelativeDocPath('/ws/docs/plan.md', 'spec.md', { requireMdExt: true }),
    '/ws/docs/spec.md',
  )
  assert.equal(
    mod.resolveRelativeDocPath('/ws/docs/plan.md', '../README.md#top', { requireMdExt: true }),
    '/ws/README.md',
  )
  assert.equal(
    mod.resolveRelativeDocPath('/ws/docs/plan.md', 'secret.txt', { requireMdExt: true }),
    null,
  )
  assert.equal(
    mod.resolveRelativeDocPath('/ws/docs/plan.md', '../../../../etc/passwd', { requireMdExt: false }),
    null,
  )
  assert.equal(
    mod.resolveRelativeDocPath('/ws/docs/plan.md', 'notes/design', { defaultMdExt: true }),
    '/ws/docs/notes/design.md',
  )
  assert.equal(mod.buildRevision({ size: 42, mtime_ns: 123456 }), '42:123456')
  assert.equal(mod.isSameStamp({ size: 42, mtime_ns: 10 }, { size: 42, mtime_ns: 10 }), true)
  assert.equal(mod.isSameStamp({ size: 42, mtime_ns: 10 }, { size: 42, mtime_ns: 11 }), false)
  const bootUrl = mod.toBootstrapDataUrl('<h1>hi</h1>')
  assert.ok(bootUrl.startsWith('data:text/html;base64,'))
  assert.ok(bootUrl.length < mod.MAX_BOOTSTRAP_URL_CHARS)
  assert.throws(() => mod.toBootstrapDataUrl('a'.repeat(900 * 1024)), /exceeds 1 MiB/)
})

test('bootstrap controller inside plugin.js: authenticates event.source and enforces protocol', () => {
  const sent = []
  const states = []
  const frameWin = { id: 'frame' }
  const rogueWin = { id: 'rogue' }
  const ctrl = mod.createBootstrapController({
    getFrameWindow: () => frameWin,
    postToFrame: (msg) => sent.push(msg),
    onStateChange: (s) => states.push(s),
    timeoutMs: 5000,
  })
  const bundle = {
    protocol: mod.BOOTSTRAP_PROTOCOL,
    bootstrapHtml: '<!doctype html><html><body>boot</body></html>',
    parts: [
      { id: 'bundle.css', kind: 'css', sha256: 'a'.repeat(64), byteLength: 6, data: 'body{}' },
      { id: 'mermaid.js', kind: 'js', sha256: 'b'.repeat(64), byteLength: 4, data: '1+1;' },
      { id: 'bundle.js', kind: 'js', sha256: 'c'.repeat(64), byteLength: 4, data: '2+2;' },
    ],
  }
  assert.equal(ctrl.start(bundle), true)
  assert.equal(
    ctrl.handleMessage({ source: rogueWin, data: { type: 'bootstrapReady', protocol: mod.BOOTSTRAP_PROTOCOL, bootNonce: 'ab'.repeat(16) } }),
    false,
  )
  assert.equal(sent.length, 0)
  assert.equal(
    ctrl.handleMessage({ source: frameWin, data: { type: 'bootstrapReady', protocol: mod.BOOTSTRAP_PROTOCOL, bootNonce: 'ab'.repeat(16) } }),
    true,
  )
  assert.equal(sent.length, 4)
  assert.equal(sent[0].type, 'bootstrapInit')
  assert.equal(ctrl.handleMessage({ source: frameWin, data: { type: 'ready' } }), false)
  assert.equal(ctrl.getState().phase, 'ready')
  ctrl.dispose()
})
