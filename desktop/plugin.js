import {
  Badge,
  Button,
  Codicon,
  EmptyState,
  ErrorState,
  Input,
  PALETTE_AREA,
  PANES_AREA,
  STATUSBAR_AREAS,
  SandboxedFrame,
  StatusDot,
  TRANSCRIPT_DIRECTIVE_AREA,
  Textarea,
  gatewayActivationEpoch,
  host,
  useTheme,
  useValue,
} from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'

export const PLUGIN_ID = 'imark'
export const PANE_ID = 'reader'
export const POLL_INTERVAL_MS = 5000
export const BOOTSTRAP_PROTOCOL = 'imark-bootstrap/v1'
export const MAX_BOOTSTRAP_URL_CHARS = 1024 * 1024
export const DEFAULT_BOOTSTRAP_TIMEOUT_MS = 15000

const NONCE_RE = /^[a-f0-9]{16,128}$/i

const VALID_COLORS = new Set(['standard', 'amber', 'green', 'blue', 'red'])
const VALID_SCOPES = new Set(['block', 'file'])
const VALID_GUEST_TYPES = new Set([
  'ready',
  'rendered',
  'toc',
  'comments',
  'meta',
  'task',
  'commentInsert',
  'commentUpdate',
  'commentRemove',
  'composer',
  'selection',
  'selectionCleared',
  'openExternal',
  'openLocal',
  'openWiki',
  'find',
  'active',
  'scrolled',
  'jump',
  'wikilinks',
])

const MAX_QUOTE_LEN = 10000
const MAX_BODY_LEN = 50000
const MAX_STRING_LEN = 1024
const MAX_URL_LEN = 2048
const MAX_ITEMS_LEN = 2000
const MAX_REVISION_LEN = 128

const SCHEME_RE = /^[A-Za-z][A-Za-z0-9+.-]*:/

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function isNonNegInt(value) {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0
}

function isPosInt(value) {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1
}

function isFiniteNonNeg(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

function normalizeRevisionField(value) {
  if (value === null || value === undefined) return { ok: true, value: null }
  if (typeof value !== 'string' || value.length === 0 || value.length > MAX_REVISION_LEN) {
    return { ok: false, value: null }
  }
  return { ok: true, value }
}

export function buildRevision(stamp) {
  if (!stamp || typeof stamp !== 'object') return null
  if (!isFiniteNonNeg(stamp.size)) return null
  const mtimePart =
    typeof stamp.mtime_ns_str === 'string' && stamp.mtime_ns_str.length > 0
      ? stamp.mtime_ns_str
      : isFiniteNonNeg(stamp.mtime_ns)
        ? String(stamp.mtime_ns)
        : null
  if (mtimePart === null) return null
  const rev = `${stamp.size}:${mtimePart}`
  return rev.length <= MAX_REVISION_LEN ? rev : rev.slice(0, MAX_REVISION_LEN)
}

export function isSameStamp(a, b) {
  if (!a || !b) return false
  if (a.size !== b.size) return false
  if (typeof a.mtime_ns_str === 'string' && typeof b.mtime_ns_str === 'string') {
    return a.mtime_ns_str === b.mtime_ns_str
  }
  return a.mtime_ns === b.mtime_ns
}

export function isSafeExternalUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || rawUrl.length === 0 || rawUrl.length > MAX_URL_LEN) {
    return false
  }
  if (/[\x00-\x1f\x7f]/.test(rawUrl)) return false
  try {
    const parsed = new URL(rawUrl)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:'
  } catch {
    return false
  }
}

export function isSafeRelativeRef(rawPath) {
  if (typeof rawPath !== 'string') return false
  const trimmed = rawPath.trim()
  if (!trimmed || trimmed.length > MAX_STRING_LEN) return false
  if (/[\x00-\x1f\x7f]/.test(trimmed)) return false
  if (trimmed.startsWith('/') || trimmed.startsWith('\\') || trimmed.startsWith('~')) return false
  if (SCHEME_RE.test(trimmed)) return false
  return true
}

export function resolveRelativeDocPath(
  activeFilePath,
  rawRelativePath,
  { defaultMdExt = false, requireMdExt = false } = {},
) {
  if (typeof activeFilePath !== 'string' || !activeFilePath.trim()) return null
  if (!isSafeRelativeRef(rawRelativePath)) return null

  const cleanRel = rawRelativePath.split('#', 1)[0].split('?', 1)[0].trim()
  if (!isSafeRelativeRef(cleanRel)) return null

  const normalizedActive = activeFilePath.replace(/\\/g, '/')
  const lastSlash = normalizedActive.lastIndexOf('/')
  const baseDir = lastSlash >= 0 ? normalizedActive.slice(0, lastSlash) : ''

  const baseParts = baseDir.split('/').filter((p) => p && p !== '.')
  const relParts = cleanRel.replace(/\\/g, '/').split('/')
  const isAbs = normalizedActive.startsWith('/')

  const out = [...baseParts]
  for (const part of relParts) {
    if (!part || part === '.') continue
    if (part === '..') {
      if (out.length === 0) return null
      out.pop()
    } else {
      out.push(part)
    }
  }

  if (out.length === 0) return null
  let joined = (isAbs ? '/' : '') + out.join('/')
  if (defaultMdExt && !/\.(md|markdown)$/i.test(joined)) {
    joined += '.md'
  }
  if (requireMdExt && !/\.(md|markdown)$/i.test(joined)) {
    return null
  }
  return joined
}

export function validateGuestMessage(data) {
  if (!isPlainObject(data)) return { ok: false, reason: 'not_object' }
  if (typeof data.type !== 'string' || data.type.length === 0 || data.type.length > 64) {
    return { ok: false, reason: 'invalid_type' }
  }
  if (data.type === 'hermes-guest-loaded') {
    return { ok: true, ignore: true, msg: { type: 'hermes-guest-loaded' } }
  }
  if (!VALID_GUEST_TYPES.has(data.type)) {
    return { ok: false, reason: 'unknown_type' }
  }

  switch (data.type) {
    case 'ready':
    case 'rendered':
    case 'selectionCleared':
      return { ok: true, msg: { type: data.type } }

    case 'toc': {
      if (!Array.isArray(data.items) || data.items.length > MAX_ITEMS_LEN) {
        return { ok: false, reason: 'invalid_toc' }
      }
      const items = []
      for (const item of data.items) {
        if (
          !isPlainObject(item) ||
          typeof item.id !== 'string' ||
          item.id.length > 256 ||
          typeof item.title !== 'string' ||
          item.title.length > 512 ||
          typeof item.level !== 'number' ||
          !Number.isInteger(item.level) ||
          item.level < 1 ||
          item.level > 6
        ) {
          return { ok: false, reason: 'invalid_toc_item' }
        }
        items.push({ id: item.id, level: item.level, title: item.title })
      }
      return { ok: true, msg: { type: 'toc', items } }
    }

    case 'comments': {
      if (!isNonNegInt(data.count) || typeof data.reviewing !== 'boolean' || !Array.isArray(data.items) || data.items.length > MAX_ITEMS_LEN) {
        return { ok: false, reason: 'invalid_comments' }
      }
      return {
        ok: true,
        msg: { type: 'comments', count: data.count, reviewing: data.reviewing, items: data.items },
      }
    }

    case 'meta': {
      if (!isNonNegInt(data.words) || !isFiniteNonNeg(data.minutes)) {
        return { ok: false, reason: 'invalid_meta' }
      }
      return { ok: true, msg: { type: 'meta', words: data.words, minutes: data.minutes } }
    }

    case 'task': {
      const rev = normalizeRevisionField(data.revision)
      if (!isNonNegInt(data.line) || typeof data.checked !== 'boolean' || !rev.ok) {
        return { ok: false, reason: 'invalid_task' }
      }
      return {
        ok: true,
        msg: { type: 'task', line: data.line, checked: data.checked, revision: rev.value },
      }
    }

    case 'commentInsert': {
      const rev = normalizeRevisionField(data.revision)
      if (
        !rev.ok ||
        typeof data.quote !== 'string' ||
        data.quote.length > MAX_QUOTE_LEN ||
        typeof data.body !== 'string' ||
        data.body.length > MAX_BODY_LEN ||
        typeof data.color !== 'string' ||
        !VALID_COLORS.has(data.color) ||
        !isNonNegInt(data.afterLine) ||
        !isPosInt(data.occurrence) ||
        typeof data.scope !== 'string' ||
        !VALID_SCOPES.has(data.scope)
      ) {
        return { ok: false, reason: 'invalid_comment_insert' }
      }
      return {
        ok: true,
        msg: {
          type: 'commentInsert',
          quote: data.quote,
          body: data.body,
          color: data.color,
          afterLine: data.afterLine,
          occurrence: data.occurrence,
          scope: data.scope,
          revision: rev.value,
        },
      }
    }

    case 'commentUpdate': {
      const rev = normalizeRevisionField(data.revision)
      if (
        !rev.ok ||
        !isNonNegInt(data.start) ||
        !isNonNegInt(data.end) ||
        data.end < data.start ||
        typeof data.body !== 'string' ||
        data.body.length > MAX_BODY_LEN ||
        typeof data.color !== 'string' ||
        !VALID_COLORS.has(data.color)
      ) {
        return { ok: false, reason: 'invalid_comment_update' }
      }
      return {
        ok: true,
        msg: {
          type: 'commentUpdate',
          start: data.start,
          end: data.end,
          body: data.body,
          color: data.color,
          revision: rev.value,
        },
      }
    }

    case 'commentRemove': {
      const rev = normalizeRevisionField(data.revision)
      if (!rev.ok || !isNonNegInt(data.start) || !isNonNegInt(data.end) || data.end < data.start) {
        return { ok: false, reason: 'invalid_comment_remove' }
      }
      return {
        ok: true,
        msg: { type: 'commentRemove', start: data.start, end: data.end, revision: rev.value },
      }
    }

    case 'composer': {
      if (typeof data.open !== 'boolean' || typeof data.dirty !== 'boolean') {
        return { ok: false, reason: 'invalid_composer' }
      }
      return { ok: true, msg: { type: 'composer', open: data.open, dirty: data.dirty } }
    }

    case 'selection': {
      if (typeof data.text !== 'string' || data.text.length > MAX_QUOTE_LEN) {
        return { ok: false, reason: 'invalid_selection' }
      }
      return { ok: true, msg: { type: 'selection', text: data.text } }
    }

    case 'openExternal': {
      if (!isSafeExternalUrl(data.url)) {
        return { ok: false, reason: 'invalid_external_url' }
      }
      return { ok: true, msg: { type: 'openExternal', url: data.url } }
    }

    case 'openLocal': {
      if (!isSafeRelativeRef(data.path)) {
        return { ok: false, reason: 'invalid_local_path' }
      }
      const anchor = typeof data.anchor === 'string' && data.anchor.length <= 512 ? data.anchor : ''
      return { ok: true, msg: { type: 'openLocal', path: data.path, anchor } }
    }

    case 'openWiki': {
      if (!isSafeRelativeRef(data.target)) {
        return { ok: false, reason: 'invalid_wiki_target' }
      }
      return { ok: true, msg: { type: 'openWiki', target: data.target } }
    }

    case 'find': {
      if (!isNonNegInt(data.count) || !isNonNegInt(data.index)) {
        return { ok: false, reason: 'invalid_find' }
      }
      return { ok: true, msg: { type: 'find', count: data.count, index: data.index } }
    }

    case 'active': {
      if (typeof data.id !== 'string' || data.id.length > 256) {
        return { ok: false, reason: 'invalid_active' }
      }
      return { ok: true, msg: { type: 'active', id: data.id } }
    }

    case 'scrolled': {
      if (!isFiniteNonNeg(data.y)) {
        return { ok: false, reason: 'invalid_scrolled' }
      }
      return { ok: true, msg: { type: 'scrolled', y: data.y } }
    }

    case 'jump': {
      if (!isFiniteNonNeg(data.from) || !isFiniteNonNeg(data.to)) {
        return { ok: false, reason: 'invalid_jump' }
      }
      return { ok: true, msg: { type: 'jump', from: data.from, to: data.to } }
    }

    case 'wikilinks': {
      if (!Array.isArray(data.targets) || data.targets.length > MAX_ITEMS_LEN) {
        return { ok: false, reason: 'invalid_wikilinks' }
      }
      const targets = []
      for (const target of data.targets) {
        if (typeof target !== 'string' || target.length > 512) {
          return { ok: false, reason: 'invalid_wikilink_item' }
        }
        targets.push(target)
      }
      return { ok: true, msg: { type: 'wikilinks', targets } }
    }

    default:
      return { ok: false, reason: 'unknown_type' }
  }
}

export function toBootstrapDataUrl(html) {
  if (typeof html !== 'string' || html.length === 0) {
    throw new Error('Bootstrap HTML must be a non-empty string.')
  }
  const bytes = new TextEncoder().encode(html)
  let binary = ''
  const chunkSize = 0x8000
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize))
  }
  const url = `data:text/html;base64,${btoa(binary)}`
  if (url.length >= MAX_BOOTSTRAP_URL_CHARS) {
    throw new Error(`Bootstrap data URL exceeds 1 MiB limit (${url.length} chars).`)
  }
  return url
}

function generateSessionId() {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID()
  }
  const bytes = new Uint8Array(16)
  globalThis.crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

export function validateBootstrapBundle(bundle) {
  if (!bundle || typeof bundle !== 'object' || Array.isArray(bundle)) {
    return { ok: false, reason: 'invalid_bundle' }
  }
  if (bundle.protocol !== BOOTSTRAP_PROTOCOL) {
    return { ok: false, reason: 'invalid_protocol' }
  }
  if (typeof bundle.bootstrapHtml !== 'string' || bundle.bootstrapHtml.length === 0) {
    return { ok: false, reason: 'missing_bootstrap_html' }
  }
  if (!Array.isArray(bundle.parts) || bundle.parts.length === 0) {
    return { ok: false, reason: 'missing_parts' }
  }
  for (const part of bundle.parts) {
    if (
      !part ||
      typeof part !== 'object' ||
      typeof part.id !== 'string' ||
      (part.kind !== 'css' && part.kind !== 'js') ||
      typeof part.sha256 !== 'string' ||
      !Number.isInteger(part.byteLength) ||
      part.byteLength < 0 ||
      typeof part.data !== 'string'
    ) {
      return { ok: false, reason: 'invalid_part' }
    }
  }
  return { ok: true }
}

export function createBootstrapController({
  frame = null,
  getFrameWindow = null,
  postToFrame = null,
  onStateChange,
  timeoutMs = DEFAULT_BOOTSTRAP_TIMEOUT_MS,
} = {}) {
  if (typeof getFrameWindow !== 'function' && frame == null) {
    throw new TypeError('createBootstrapController requires frame or getFrameWindow for event.source authentication.')
  }

  let state = { phase: 'idle', code: null, message: '' }
  let activeBundle = null
  let activeBootNonce = null
  let activeSessionId = null
  let timer = 0

  function resolveFrameWindow() {
    if (typeof getFrameWindow === 'function') return getFrameWindow()
    return frame?.contentWindow ?? null
  }

  function sendToFrame(payload) {
    if (typeof postToFrame === 'function') {
      postToFrame(payload)
      return
    }
    resolveFrameWindow()?.postMessage(payload, '*')
  }

  function emitState(next) {
    state = next
    onStateChange?.(state)
  }

  function clearTimer() {
    if (timer) {
      clearTimeout(timer)
      timer = 0
    }
  }

  function fail(code, message) {
    clearTimer()
    emitState({ phase: 'failed', code, message })
  }

  function start(bundle) {
    const valid = validateBootstrapBundle(bundle)
    if (!valid.ok) {
      fail(valid.reason, 'Invalid renderer bootstrap bundle.')
      return false
    }
    clearTimer()
    activeBundle = bundle
    activeBootNonce = null
    activeSessionId = null
    emitState({ phase: 'loading', code: null, message: 'Waiting for sandboxed bootstrap…' })
    timer = setTimeout(() => {
      fail('host_timeout', 'Timed out waiting for sandboxed renderer bootstrap.')
    }, timeoutMs)
    return true
  }

  function handleMessage(event) {
    const expectedWindow = resolveFrameWindow()
    if (!event || typeof event !== 'object' || !expectedWindow || event.source !== expectedWindow) {
      return false
    }
    const msg = event.data

    if (!msg || typeof msg !== 'object' || Array.isArray(msg)) return false
    if (msg.type === 'hermes-guest-loaded') return true

    if (msg.type === 'bootstrapReady') {
      if (!activeBundle || (state.phase !== 'loading' && state.phase !== 'ready')) return true
      if (msg.protocol !== BOOTSTRAP_PROTOCOL) {
        fail('invalid_protocol', 'Unexpected bootstrap protocol from guest.')
        return true
      }
      if (typeof msg.bootNonce !== 'string' || !NONCE_RE.test(msg.bootNonce)) {
        fail('invalid_nonce', 'Invalid bootstrap nonce from guest.')
        return true
      }
      if (activeBootNonce === msg.bootNonce) {
        return true
      }

      clearTimer()
      activeBootNonce = msg.bootNonce
      activeSessionId = generateSessionId()
      emitState({ phase: 'loading', code: null, message: 'Sending verified renderer parts…' })
      timer = setTimeout(() => {
        fail('host_timeout', 'Timed out waiting for sandboxed renderer bootstrap.')
      }, timeoutMs)

      sendToFrame({
        type: 'bootstrapInit',
        protocol: BOOTSTRAP_PROTOCOL,
        bootNonce: activeBootNonce,
        sessionId: activeSessionId,
        totalParts: activeBundle.parts.length,
      })

      activeBundle.parts.forEach((part, index) => {
        sendToFrame({
          type: 'bootstrapPart',
          protocol: BOOTSTRAP_PROTOCOL,
          bootNonce: activeBootNonce,
          sessionId: activeSessionId,
          index,
          id: part.id,
          kind: part.kind,
          sha256: part.sha256,
          byteLength: part.byteLength,
          data: part.data,
        })
      })
      return true
    }

    if (msg.type === 'bootstrapError') {
      const code = typeof msg.code === 'string' && msg.code.length <= 64 ? msg.code : 'bootstrap_error'
      const message =
        typeof msg.message === 'string' && msg.message.length <= 512
          ? msg.message
          : 'Renderer bootstrap failed.'
      fail(code, message)
      return true
    }

    if (msg.type === 'ready') {
      if (state.phase === 'loading') {
        clearTimer()
        emitState({ phase: 'ready', code: null, message: '' })
      }
      return false
    }

    return false
  }

  function dispose() {
    clearTimer()
    activeBundle = null
    activeBootNonce = null
    activeSessionId = null
  }

  return {
    start,
    handleMessage,
    dispose,
    getState: () => state,
  }
}

function getActiveProfileKey() {
  try {
    const profile = host?.state?.profile?.get?.()
    if (typeof profile === 'string' && profile.trim()) return profile.trim()
  } catch {
    // Fallback to default
  }
  return 'default'
}

function isPaneVisibleNow() {
  try {
    if (typeof host?.paneVisibility === 'function') {
      const vis = host.paneVisibility(`${PLUGIN_ID}:${PANE_ID}`)
      if (vis === false) return false
      if (vis && typeof vis === 'object' && typeof vis.get === 'function') {
        return vis.get() !== false
      }
    }
  } catch {
    // Feature detection fallback
  }
  return true
}

function currentGatewayEpoch() {
  try {
    return typeof gatewayActivationEpoch === 'function' ? gatewayActivationEpoch() : null
  } catch {
    return null
  }
}

function cacheKey(profileKey, filePath) {
  return `${profileKey}::${filePath}`
}

function getBundleSignature(bundle) {
  if (!bundle || !Array.isArray(bundle.parts)) return null
  return {
    bootstrapHtml: bundle.bootstrapHtml,
    partHashes: bundle.parts.map((p) => p.sha256),
  }
}

function isSameBundleSignature(a, b) {
  if (!a || !b) return false
  if (a.bootstrapHtml !== b.bootstrapHtml) return false
  if (a.partHashes.length !== b.partHashes.length) return false
  for (let i = 0; i < a.partHashes.length; i++) {
    if (a.partHashes[i] !== b.partHashes[i]) return false
  }
  return true
}

function parseErrorPayload(err, fallbackMsg) {
  if (err && typeof err === 'object') {
    const body = err.body || err.data || err
    const code =
      (body && typeof body.error === 'string' && body.error) ||
      (typeof err.code === 'string' && err.code) ||
      ''
    const message =
      (body && typeof body.message === 'string' && body.message) ||
      (typeof err.message === 'string' && err.message) ||
      fallbackMsg
    const status = typeof err.status === 'number' ? err.status : null
    return { code, message, status }
  }
  return { code: '', message: String(err || fallbackMsg), status: null }
}

const STYLES = {
  root: {
    display: 'flex',
    flexDirection: 'column',
    height: '100%',
    minHeight: 0,
    backgroundColor: 'var(--ui-bg)',
    color: 'var(--ui-text)',
    fontSize: '0.8125rem',
  },
  header: {
    display: 'flex',
    flexDirection: 'column',
    gap: '6px',
    padding: '8px 10px',
    borderBottom: '1px solid var(--ui-border)',
    backgroundColor: 'var(--ui-bg-elevated)',
  },
  pathRow: {
    display: 'flex',
    alignItems: 'center',
    gap: '6px',
  },
  toolbarRow: {
    display: 'flex',
    alignItems: 'center',
    flexWrap: 'wrap',
    gap: '4px',
  },
  banner: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '8px',
    padding: '6px 10px',
    borderBottom: '1px solid var(--ui-border)',
    backgroundColor: 'var(--ui-bg-subtle)',
    color: 'var(--ui-text)',
    fontSize: '0.75rem',
  },
  conflictBanner: {
    display: 'flex',
    flexDirection: 'column',
    gap: '6px',
    padding: '8px 10px',
    borderBottom: '1px solid var(--ui-danger)',
    backgroundColor: 'var(--ui-bg-subtle)',
    color: 'var(--ui-text)',
    fontSize: '0.75rem',
  },
  findBar: {
    display: 'flex',
    alignItems: 'center',
    gap: '6px',
    padding: '6px 10px',
    borderBottom: '1px solid var(--ui-border)',
    backgroundColor: 'var(--ui-bg-elevated)',
  },
  drawer: {
    maxHeight: '220px',
    overflowY: 'auto',
    borderBottom: '1px solid var(--ui-border)',
    backgroundColor: 'var(--ui-bg-elevated)',
    padding: '6px 10px',
    display: 'flex',
    flexDirection: 'column',
    gap: '6px',
  },
  body: {
    flex: 1,
    minHeight: 0,
    display: 'flex',
    flexDirection: 'column',
    position: 'relative',
  },
  frame: {
    width: '100%',
    height: '100%',
    border: '0',
    flex: 1,
    minHeight: 0,
  },
  editorWrap: {
    display: 'flex',
    flexDirection: 'column',
    flex: 1,
    minHeight: 0,
    padding: '8px 10px',
    gap: '8px',
  },
  textarea: {
    flex: 1,
    minHeight: '220px',
    width: '100%',
    resize: 'none',
    fontFamily: 'var(--ui-font-mono, monospace)',
    fontSize: '0.8125rem',
    lineHeight: '1.5',
  },
  noteCard: {
    border: '1px solid var(--ui-border)',
    borderRadius: '6px',
    padding: '6px 8px',
    backgroundColor: 'var(--ui-bg)',
    display: 'flex',
    flexDirection: 'column',
    gap: '4px',
  },
}

// Module-level cache scoped by `${profile}::${path}` — cleared on dispose/register.
const profileDocCache = new Map()

export function validateImarkDirectiveAttrs(attrs) {
  if (!isPlainObject(attrs)) return { ok: false, reason: 'invalid_attrs' }
  const rawFile = attrs.file
  if (typeof rawFile !== 'string') return { ok: false, reason: 'missing_file' }
  const file = rawFile.trim()
  if (!file || file.length > MAX_STRING_LEN) return { ok: false, reason: 'invalid_file_length' }
  if (/[\x00-\x1f\x7f]/.test(file)) return { ok: false, reason: 'control_chars' }
  if (file.startsWith('\\\\') || file.startsWith('//')) return { ok: false, reason: 'unsafe_unc' }
  if (SCHEME_RE.test(file)) return { ok: false, reason: 'unsafe_scheme' }
  const segments = file.replace(/\\/g, '/').split('/')
  if (segments.includes('..')) return { ok: false, reason: 'path_traversal' }
  if (!file.startsWith('/') && !file.startsWith('~/')) {
    return { ok: false, reason: 'relative_path' }
  }
  if (!/\.(md|markdown)$/i.test(file)) return { ok: false, reason: 'invalid_extension' }

  let line = null
  if (attrs.line !== undefined && attrs.line !== null && attrs.line !== '') {
    if (typeof attrs.line !== 'string' || !/^[1-9][0-9]{0,6}$/.test(attrs.line.trim())) {
      return { ok: false, reason: 'invalid_line' }
    }
    line = Number.parseInt(attrs.line.trim(), 10)
  }

  let title = ''
  if (attrs.title !== undefined && attrs.title !== null) {
    if (typeof attrs.title !== 'string' || attrs.title.length > 256 || /[\x00-\x1f\x7f]/.test(attrs.title)) {
      return { ok: false, reason: 'invalid_title' }
    }
    title = attrs.title.trim()
  }

  return { ok: true, file, line, title }
}

export function createImarkRuntime(ctx) {
  const listeners = new Set()
  const reviewsByNonce = new Map()
  const deliveriesByNonce = new Map()
  const dismissedNonces = new Set()
  let pendingOpenDoc = null
  let activeDocPath = ''
  let activeDocCanonical = ''
  let decidingNonce = null
  let health = { ok: true, platform: '', appAvailable: false }
  let disposed = false
  let pollStop = null
  const unsubs = []

  const notify = () => {
    for (const fn of [...listeners]) {
      try {
        fn()
      } catch {
        // Ignore subscriber errors
      }
    }
  }

  const deliveryStorageKey = (nonce) => `pendingDelivery:${nonce}`

  const getStoredDelivery = (nonce) => {
    try {
      const val = ctx?.storage?.get?.(deliveryStorageKey(nonce), null)
      return isPlainObject(val) ? val : null
    } catch {
      return null
    }
  }

  const setStoredDelivery = (nonce, value) => {
    try {
      ctx?.storage?.set?.(deliveryStorageKey(nonce), value)
    } catch {
      // Non-fatal
    }
  }

  const getState = () => ({
    reviews: [...reviewsByNonce.values()],
    deliveries: [...deliveriesByNonce.entries()].map(([nonce, info]) => ({ nonce, ...info })),
    decidingNonce,
    pendingOpenDoc,
    activeDocPath,
    activeDocCanonical,
    health,
  })

  const subscribe = (fn) => {
    listeners.add(fn)
    return () => listeners.delete(fn)
  }

  const setHealth = (nextHealth) => {
    if (!isPlainObject(nextHealth)) return
    health = {
      ok: Boolean(nextHealth.ok),
      platform: typeof nextHealth.platform === 'string' ? nextHealth.platform : '',
      appAvailable: Boolean(nextHealth.appAvailable),
    }
    notify()
  }

  const setActiveDoc = (filePath, canonicalPath) => {
    activeDocPath = typeof filePath === 'string' ? filePath : ''
    activeDocCanonical = typeof canonicalPath === 'string' ? canonicalPath : ''
    notify()
  }

  const consumePendingOpenDoc = () => {
    const req = pendingOpenDoc
    pendingOpenDoc = null
    return req
  }

  const requestOpenDocument = (filePath, { line = null, reveal = true } = {}) => {
    if (typeof filePath !== 'string' || !filePath.trim()) return
    pendingOpenDoc = {
      path: filePath.trim(),
      line: Number.isInteger(line) && line >= 1 ? line : null,
    }
    if (reveal) {
      try {
        host?.revealPane?.(`${PLUGIN_ID}:${PANE_ID}`)
      } catch {
        // Non-fatal
      }
    }
    notify()
  }

  const getActiveReviewForDoc = (filePath, canonicalPath) => {
    const canon = typeof canonicalPath === 'string' && canonicalPath ? canonicalPath : ''
    const raw = typeof filePath === 'string' && filePath ? filePath : ''
    if (!canon && !raw) return null
    const all = [...reviewsByNonce.values()]
    for (let i = all.length - 1; i >= 0; i--) {
      const r = all[i]
      if (canon && r.canonicalPath === canon) return r
      if (raw && r.file === raw) return r
    }
    return null
  }

  const hasOutstandingDeliveries = () => {
    for (const info of deliveriesByNonce.values()) {
      if (
        info.status === 'submitting' ||
        info.status === 'submit_failed' ||
        info.status === 'ambiguous' ||
        info.status === 'missing_session'
      ) {
        return true
      }
    }
    return false
  }

  const dismissDelivery = (nonce) => {
    if (typeof nonce !== 'string' || !nonce) return
    dismissedNonces.add(nonce)
    const existing = deliveriesByNonce.get(nonce)
    const stored = getStoredDelivery(nonce)
    const wasAmbiguous = stored?.status === 'ambiguous' || existing?.status === 'ambiguous'
    setStoredDelivery(nonce, {
      status: 'dismissed',
      wasAmbiguous: Boolean(wasAmbiguous),
      previousStatus: existing?.status || stored?.previousStatus || stored?.status || null,
      at: Date.now(),
    })
    deliveriesByNonce.delete(nonce)
    notify()
  }

  const acknowledgeOnly = async (nonce) => {
    if (disposed || typeof ctx?.rest !== 'function') return false
    const existing = deliveriesByNonce.get(nonce)
    const review = reviewsByNonce.get(nonce)
    const payload = existing?.payload || review || { nonce }
    const targetSessionId =
      typeof payload.sessionId === 'string' && payload.sessionId.trim()
        ? payload.sessionId.trim()
        : undefined
    const targetProfile =
      typeof payload.profile === 'string' && payload.profile.trim()
        ? payload.profile.trim()
        : getActiveProfileKey()
    try {
      await ctx.rest('/review/acknowledge', {
        method: 'POST',
        body: {
          nonce,
          sessionId: targetSessionId,
          profile: targetProfile,
        },
      })
      dismissedNonces.delete(nonce)
      setStoredDelivery(nonce, null)
      deliveriesByNonce.set(nonce, { status: 'acknowledged', error: null, payload })
      reviewsByNonce.delete(nonce)
      notify()
      return true
    } catch (err) {
      const parsed = parseErrorPayload(err, 'Failed to acknowledge review delivery.')
      deliveriesByNonce.set(nonce, {
        status: 'ambiguous',
        error: parsed.message,
        payload,
      })
      notify()
      return false
    }
  }

  const attemptSubmitAndAck = async (payload, { userInitiated = false } = {}) => {
    if (disposed || !payload || typeof payload.nonce !== 'string') return false
    const nonce = payload.nonce
    const currentProfile = getActiveProfileKey()
    if (typeof payload.profile === 'string' && payload.profile.trim() && payload.profile.trim() !== currentProfile) {
      return false
    }

    const deliveryMode = payload.deliveryMode || reviewsByNonce.get(nonce)?.deliveryMode || 'tool'
    if (deliveryMode !== 'async') {
      return false
    }

    if (!userInitiated && dismissedNonces.has(nonce)) {
      return false
    }

    const currentDelivery = deliveriesByNonce.get(nonce)
    if (!userInitiated && currentDelivery) {
      if (
        currentDelivery.status === 'submitting' ||
        currentDelivery.status === 'submit_failed' ||
        currentDelivery.status === 'ambiguous' ||
        currentDelivery.status === 'missing_session' ||
        currentDelivery.status === 'acknowledged'
      ) {
        return false
      }
    }

    if (payload.deliveryState === 'acknowledged') {
      setStoredDelivery(nonce, null)
      deliveriesByNonce.set(nonce, { status: 'acknowledged', error: null, payload })
      reviewsByNonce.delete(nonce)
      notify()
      return true
    }

    const targetSessionId =
      typeof payload.sessionId === 'string' && payload.sessionId.trim()
        ? payload.sessionId.trim()
        : ''

    if (!userInitiated) {
      const stored = getStoredDelivery(nonce)
      if (stored) {
        if (!targetSessionId) {
          deliveriesByNonce.set(nonce, {
            status: 'missing_session',
            error:
              'Review has no target chat session ID; cannot auto-deliver without risking the wrong chat. Acknowledge or Dismiss once handled.',
            payload,
          })
        } else {
          deliveriesByNonce.set(nonce, {
            status: 'ambiguous',
            error:
              stored.status === 'dismissed'
                ? 'Review decision was previously dismissed or may have already been submitted before reload. Acknowledge if delivered, or click Retry Submit.'
                : 'Review decision may have already been submitted before reload. Acknowledge if delivered, or click Retry Submit.',
            payload,
          })
        }
        notify()
        return false
      }
    }

    if (userInitiated && typeof ctx?.rest === 'function') {
      try {
        const pendingRes = await ctx.rest('/review/pending')
        const serverItems = Array.isArray(pendingRes?.reviews) ? pendingRes.reviews : []
        const serverItem = serverItems.find((r) => r && r.nonce === nonce)
        if (!serverItem || serverItem.deliveryState === 'acknowledged' || serverItem.status !== 'decided') {
          setStoredDelivery(nonce, null)
          deliveriesByNonce.set(nonce, { status: 'acknowledged', error: null, payload })
          reviewsByNonce.delete(nonce)
          notify()
          return false
        }
        if ((serverItem.deliveryMode || 'tool') !== 'async') {
          setStoredDelivery(nonce, null)
          deliveriesByNonce.delete(nonce)
          notify()
          return false
        }
      } catch {
        deliveriesByNonce.set(nonce, {
          status: 'ambiguous',
          error: 'Unable to verify review state with server before retry.',
          payload,
        })
        notify()
        return false
      }
    }

    if (!targetSessionId) {
      deliveriesByNonce.set(nonce, {
        status: 'missing_session',
        error:
          'Review has no target chat session ID; cannot auto-deliver without risking the wrong chat. Acknowledge or Dismiss once handled.',
        payload,
      })
      notify()
      return false
    }

    const promptText = typeof payload.formattedPrompt === 'string' ? payload.formattedPrompt : ''

    deliveriesByNonce.set(nonce, { status: 'submitting', error: null, payload })
    notify()

    let sent = false
    let submitThrew = false
    try {
      sent = Boolean(host?.composer?.submit?.(targetSessionId, promptText))
    } catch (err) {
      submitThrew = true
      const msg = err && typeof err.message === 'string' ? err.message : 'Composer submit threw an error.'
      setStoredDelivery(nonce, { status: 'ambiguous', at: Date.now() })
      deliveriesByNonce.set(nonce, { status: 'ambiguous', error: msg, payload })
      notify()
      return false
    }

    if (!sent && !submitThrew) {
      const msg = `Target chat session "${targetSessionId}" has no visible composer. Open that chat and click Retry.`
      deliveriesByNonce.set(nonce, { status: 'submit_failed', error: msg, payload })
      notify()
      return false
    }

    // Mark ambiguous before network ack so a reload mid-ack never auto-resubmits.
    setStoredDelivery(nonce, { status: 'ambiguous', at: Date.now() })
    return acknowledgeOnly(nonce)
  }

  const refreshPendingReviews = async () => {
    if (disposed || typeof ctx?.rest !== 'function') return
    try {
      const res = await ctx.rest('/review/pending')
      if (disposed || !res || !Array.isArray(res.reviews)) return
      const currentProfile = getActiveProfileKey()
      const seen = new Set()
      const profileItems = []
      for (const item of res.reviews) {
        if (!isPlainObject(item) || typeof item.nonce !== 'string') continue
        if (typeof item.profile === 'string' && item.profile.trim() && item.profile.trim() !== currentProfile) {
          continue
        }
        seen.add(item.nonce)
        reviewsByNonce.set(item.nonce, item)
        profileItems.push(item)
      }
      for (const existingNonce of [...reviewsByNonce.keys()]) {
        if (!seen.has(existingNonce)) {
          reviewsByNonce.delete(existingNonce)
        }
      }
      for (const [dNonce, dInfo] of [...deliveriesByNonce.entries()]) {
        if (dInfo.status === 'acknowledged') continue
        const serverItem = reviewsByNonce.get(dNonce)
        if (
          !serverItem ||
          serverItem.status !== 'decided' ||
          serverItem.deliveryState === 'acknowledged' ||
          (serverItem.deliveryMode || 'tool') !== 'async'
        ) {
          setStoredDelivery(dNonce, null)
          deliveriesByNonce.set(dNonce, { status: 'acknowledged', error: null, payload: dInfo.payload })
        }
      }
      notify()
      for (const item of profileItems) {
        if (item.status === 'decided' && item.deliveryMode === 'async') {
          await attemptSubmitAndAck(item, { userInitiated: false })
        }
      }
    } catch {
      // Non-fatal polling recovery
    }
  }

  const decideReview = async (review, decision) => {
    if (disposed || !review || typeof review.nonce !== 'string' || typeof ctx?.rest !== 'function') {
      return { ok: false, error: 'No active review.' }
    }
    const nonce = review.nonce
    if (decidingNonce === nonce) {
      return { ok: false, error: 'Decision already in flight.' }
    }
    decidingNonce = nonce
    notify()
    try {
      const res = await ctx.rest('/review/decide', {
        method: 'POST',
        body: {
          nonce,
          decision,
          sessionId: review.sessionId ?? undefined,
          path: review.canonicalPath || review.file || undefined,
          profile: getActiveProfileKey(),
        },
      })
      if (disposed) return { ok: false, error: 'Plugin disposed.' }
      reviewsByNonce.set(nonce, {
        ...review,
        ...res,
        status: res.deliveryState === 'acknowledged' ? 'acknowledged' : 'decided',
      })
      const mode = res.deliveryMode || review.deliveryMode || 'tool'
      if (res.deliveryState === 'acknowledged') {
        setStoredDelivery(nonce, null)
        deliveriesByNonce.set(nonce, { status: 'acknowledged', error: null, payload: res })
        reviewsByNonce.delete(nonce)
        notify()
      } else if (res.alreadyDecided) {
        if (mode === 'async') {
          const targetSid =
            typeof res.sessionId === 'string' && res.sessionId.trim() ? res.sessionId.trim() : ''
          deliveriesByNonce.set(nonce, {
            status: targetSid ? 'ambiguous' : 'missing_session',
            error: targetSid
              ? 'Review was already decided; delivery is pending elsewhere. Click Retry Submit to send again or Acknowledge Only to dismiss.'
              : 'Review was already decided and has no target chat session ID. Acknowledge or Dismiss once handled.',
            payload: res,
          })
        }
        notify()
      } else {
        notify()
        if (mode === 'async') {
          await attemptSubmitAndAck(res, { userInitiated: false })
        }
      }
      return { ok: true, res }
    } catch (err) {
      const parsed = parseErrorPayload(err, 'Failed to record review decision.')
      return { ok: false, error: parsed.message, code: parsed.code }
    } finally {
      decidingNonce = null
      notify()
    }
  }

  const decideActiveReview = async (decision) => {
    const target = getActiveReviewForDoc(activeDocPath, activeDocCanonical)
    if (!target || target.status !== 'pending') {
      return { ok: false, error: 'No active pending review for the current document.' }
    }
    return decideReview(target, decision)
  }

  const openActiveInApp = async () => {
    if (typeof ctx?.rest !== 'function') return { ok: false, error: 'REST unavailable.' }
    if (!activeDocPath) {
      requestOpenDocument('', { reveal: true })
      host?.revealPane?.(`${PLUGIN_ID}:${PANE_ID}`)
      return { ok: false, error: 'No active Markdown document.' }
    }
    try {
      await ctx.rest('/app/open', { method: 'POST', body: { path: activeDocPath } })
      return { ok: true }
    } catch (err) {
      const parsed = parseErrorPayload(err, 'Failed to open in Imark.app.')
      return { ok: false, error: parsed.message }
    }
  }

  if (typeof ctx?.onEvent === 'function') {
    const offOpened = ctx.onEvent('plugin.imark.review.opened', (ev) => {
      const p = ev?.payload
      if (!isPlainObject(p) || typeof p.nonce !== 'string') return
      const currentProfile = getActiveProfileKey()
      if (typeof p.profile === 'string' && p.profile.trim() && p.profile.trim() !== currentProfile) {
        return
      }
      reviewsByNonce.set(p.nonce, {
        nonce: p.nonce,
        file: p.file || '',
        canonicalPath: p.canonical_path || p.canonicalPath || '',
        ephemeral: Boolean(p.ephemeral),
        sessionId: p.session_id ?? p.sessionId ?? null,
        profile: p.profile ?? currentProfile,
        status: 'pending',
        deliveryState: 'pending',
      })
      if (typeof p.file === 'string' && p.file.trim()) {
        requestOpenDocument(p.file.trim(), { reveal: true })
      } else {
        notify()
      }
    })
    if (typeof offOpened === 'function') unsubs.push(offOpened)

    const offDecided = ctx.onEvent('plugin.imark.review.decided', (ev) => {
      const p = ev?.payload
      if (!isPlainObject(p) || typeof p.nonce !== 'string') return
      const currentProfile = getActiveProfileKey()
      if (typeof p.profile === 'string' && p.profile.trim() && p.profile.trim() !== currentProfile) {
        return
      }
      const mode = p.deliveryMode || reviewsByNonce.get(p.nonce)?.deliveryMode || 'tool'
      reviewsByNonce.set(p.nonce, {
        ...(reviewsByNonce.get(p.nonce) || {}),
        ...p,
        deliveryMode: mode,
        status: 'decided',
      })
      notify()
      if (mode === 'async') {
        void attemptSubmitAndAck({ ...p, deliveryMode: mode }, { userInitiated: false })
      }
    })
    if (typeof offDecided === 'function') unsubs.push(offDecided)
  }

  if (typeof ctx?.setInterval === 'function') {
    pollStop = ctx.setInterval(() => {
      if (reviewsByNonce.size > 0 || hasOutstandingDeliveries()) {
        void refreshPendingReviews()
      }
    }, POLL_INTERVAL_MS)
  }

  if (typeof ctx?.rest === 'function') {
    void refreshPendingReviews()
  }

  const dispose = () => {
    disposed = true
    pollStop?.()
    pollStop = null
    for (const off of unsubs) {
      try {
        off()
      } catch {
        // Non-fatal
      }
    }
    unsubs.length = 0
    listeners.clear()
    reviewsByNonce.clear()
    deliveriesByNonce.clear()
    dismissedNonces.clear()
  }

  return {
    getState,
    subscribe,
    setHealth,
    setActiveDoc,
    consumePendingOpenDoc,
    requestOpenDocument,
    getActiveReviewForDoc,
    refreshPendingReviews,
    decideReview,
    decideActiveReview,
    attemptSubmitAndAck,
    acknowledgeOnly,
    dismissDelivery,
    openActiveInApp,
    dispose,
  }
}

export function ImarkDirectiveCard({ attrs, ctx, runtime }) {
  const validated = validateImarkDirectiveAttrs(attrs)
  const [appStatus, setAppStatus] = useState(null)

  if (!validated.ok) return null

  const { file, line, title } = validated
  const displayLabel = title || file

  const handleOpenReader = () => {
    runtime?.requestOpenDocument?.(file, { line, reveal: true })
  }

  const handleOpenApp = async () => {
    if (typeof ctx?.rest !== 'function') return
    try {
      await ctx.rest('/app/open', { method: 'POST', body: { path: file } })
      setAppStatus(null)
    } catch (err) {
      const parsed = parseErrorPayload(err, 'Failed to open in Imark.app.')
      setAppStatus(parsed.message)
    }
  }

  return jsxs('div', {
    'data-testid': 'imark-directive-card',
    style: {
      display: 'flex',
      flexDirection: 'column',
      gap: '6px',
      padding: '8px 10px',
      border: '1px solid var(--ui-border)',
      borderRadius: '8px',
      backgroundColor: 'var(--ui-bg-elevated)',
      color: 'var(--ui-text)',
      fontSize: '0.8125rem',
    },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0 },
            children: [
              jsx(Codicon, { name: 'markdown' }),
              jsx('strong', { style: { overflow: 'hidden', textOverflow: 'ellipsis' }, children: displayLabel }),
              line !== null &&
                jsx('span', {
                  style: { color: 'var(--ui-text-secondary)', fontSize: '0.75rem' },
                  children: `:${line}`,
                }),
            ],
          }),
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px' },
            children: [
              jsx(Button, {
                variant: 'secondary',
                size: 'sm',
                'data-testid': 'imark-directive-open-reader',
                onClick: handleOpenReader,
                children: 'Open Reader',
              }),
              jsx(Button, {
                variant: 'ghost',
                size: 'sm',
                'data-testid': 'imark-directive-open-app',
                onClick: handleOpenApp,
                children: 'Open in Imark.app',
              }),
            ],
          }),
        ],
      }),
      title &&
        jsx('div', {
          style: { color: 'var(--ui-text-secondary)', fontSize: '0.75rem' },
          children: file,
        }),
      appStatus &&
        jsx('div', {
          style: { color: 'var(--ui-danger)', fontSize: '0.75rem' },
          children: appStatus,
        }),
    ],
  })
}

export function ImarkStatusIndicator({ runtime }) {
  const [, setTick] = useState(0)
  useEffect(() => {
    if (!runtime?.subscribe) return undefined
    return runtime.subscribe(() => setTick((n) => n + 1))
  }, [runtime])

  const state = runtime?.getState?.() || { reviews: [], deliveries: [], activeDocPath: '' }
  const failedOrAmbiguous = state.deliveries.filter(
    (d) => d.status === 'submit_failed' || d.status === 'ambiguous' || d.status === 'missing_session',
  )
  const pendingReviews = state.reviews.filter((r) => r.status === 'pending')

  let label = 'Imark'
  let tone = null
  if (failedOrAmbiguous.length > 0) {
    label = `Imark: Retry delivery (${failedOrAmbiguous.length})`
    tone = 'danger'
  } else if (pendingReviews.length > 0) {
    label =
      pendingReviews.length === 1
        ? 'Imark: Review pending'
        : `Imark: ${pendingReviews.length} reviews pending`
    tone = 'warning'
  } else if (state.activeDocPath) {
    const base = state.activeDocPath.split(/[\\/]/).pop() || state.activeDocPath
    label = `Imark: ${base}`
  }

  return jsxs('button', {
    type: 'button',
    'data-testid': 'imark-statusbar',
    'aria-label': 'Imark status',
    onClick: () => {
      try {
        host?.revealPane?.(`${PLUGIN_ID}:${PANE_ID}`)
      } catch {
        // Non-fatal
      }
    },
    style: {
      display: 'inline-flex',
      alignItems: 'center',
      gap: '5px',
      background: 'transparent',
      border: 'none',
      color: 'var(--ui-text-secondary)',
      cursor: 'pointer',
      fontSize: '0.75rem',
      padding: '2px 6px',
    },
    title: 'Open Imark reader pane',
    children: [
      tone && jsx(StatusDot, { tone }),
      jsx('span', { children: label }),
    ],
  })
}

export function ImarkPane({ ctx, runtime }) {
  const themeState = typeof useTheme === 'function' ? useTheme() : { resolvedMode: 'light' }
  const resolvedMode = themeState?.resolvedMode === 'dark' ? 'dark' : 'light'

  const [, setRuntimeTick] = useState(0)
  useEffect(() => {
    if (!runtime?.subscribe) return undefined
    return runtime.subscribe(() => setRuntimeTick((n) => n + 1))
  }, [runtime])

  const activeProfileAtom = host?.state?.profile
  const activeProfile =
    typeof useValue === 'function' && activeProfileAtom ? useValue(activeProfileAtom) : null
  const profileKey =
    (typeof activeProfile === 'string' && activeProfile.trim()) || getActiveProfileKey()

  const visibilityAtom =
    typeof host?.paneVisibility === 'function' ? host.paneVisibility(`${PLUGIN_ID}:${PANE_ID}`) : null
  const subscribedVisibility =
    typeof useValue === 'function' && visibilityAtom && typeof visibilityAtom === 'object'
      ? useValue(visibilityAtom)
      : visibilityAtom
  const paneVisible = subscribedVisibility !== false

  const [pathInput, setPathInput] = useState(() => {
    const stored = ctx.storage?.get?.(`lastPath:${profileKey}`, '')
    return typeof stored === 'string' ? stored : ''
  })
  const [activePath, setActivePath] = useState('')
  const [docContent, setDocContent] = useState('')
  const [docStamp, setDocStamp] = useState(null)
  const [notes, setNotes] = useState([])
  const [localImages, setLocalImages] = useState({})
  const [loading, setLoading] = useState(false)
  const [docError, setDocError] = useState(null)

  const [bootstrapUrl, setBootstrapUrl] = useState('')
  const [bootGen, setBootGen] = useState(0)
  const [bootstrapState, setBootstrapState] = useState({ phase: 'idle', code: null, message: '' })
  const [shellError, setShellError] = useState(null)
  const [health, setHealth] = useState({ ok: true, platform: '', appAvailable: false })

  const [mode, setMode] = useState('view') // 'view' | 'edit'
  const [draftSource, setDraftSource] = useState('')
  const [sourceDirty, setSourceDirty] = useState(false)
  const [guestComposer, setGuestComposer] = useState({ open: false, dirty: false })

  const [reviewing, setReviewing] = useState(false)
  const [outlineOpen, setOutlineOpen] = useState(false)
  const [notesOpen, setNotesOpen] = useState(false)
  const [tocItems, setTocItems] = useState([])
  const [findOpen, setFindOpen] = useState(false)
  const [findQuery, setFindQuery] = useState('')
  const [findState, setFindState] = useState({ count: 0, index: 0 })

  const [deferredReload, setDeferredReload] = useState(null)
  const [pendingFileSwitch, setPendingFileSwitch] = useState(null)
  const [staleConflict, setStaleConflict] = useState(null)
  const [actionStatus, setActionStatus] = useState(null)
  const [docActiveReview, setDocActiveReview] = useState(null)

  const frameRef = useRef(null)
  const bootstrapCtrlRef = useRef(null)
  const loadedBundleSigRef = useRef(null)
  const guestReadyRef = useRef(false)
  const pendingRenderRef = useRef(null)
  const pendingScrollLineRef = useRef(null)
  const scrollByKeyRef = useRef(new Map())
  const dirtyDraftsRef = useRef(new Map())
  const activePathRef = useRef(activePath)
  const activeCanonicalRef = useRef('')
  const activeStampRef = useRef(docStamp)
  const activeRevisionRef = useRef(null)
  const activeDocContentRef = useRef(docContent)
  const activeLocalImagesRef = useRef(localImages)
  const profileKeyRef = useRef(profileKey)
  const prevProfileEffectRef = useRef(profileKey)
  const lastEpochRef = useRef(currentGatewayEpoch())
  const prevPaneVisibleRef = useRef(paneVisible)
  const isDirtyRef = useRef(false)
  const modeRef = useRef(mode)
  const draftSourceRef = useRef(draftSource)
  const sourceDirtyRef = useRef(sourceDirty)
  const resolvedModeRef = useRef(resolvedMode)

  activePathRef.current = activePath
  activeStampRef.current = docStamp
  activeRevisionRef.current = buildRevision(docStamp)
  activeDocContentRef.current = docContent
  activeLocalImagesRef.current = localImages
  profileKeyRef.current = profileKey
  isDirtyRef.current = Boolean(guestComposer.dirty || sourceDirty)
  modeRef.current = mode
  draftSourceRef.current = draftSource
  sourceDirtyRef.current = sourceDirty
  resolvedModeRef.current = resolvedMode

  const sendToGuest = useCallback((payload) => {
    if (!guestReadyRef.current) return false
    const cw = frameRef.current?.contentWindow
    if (!cw) return false
    cw.postMessage(payload, '*')
    return true
  }, [])

  const postRender = useCallback(
    (payload) => {
      if (!guestReadyRef.current || !frameRef.current?.contentWindow) {
        pendingRenderRef.current = payload
        return
      }
      pendingRenderRef.current = null
      sendToGuest(payload)
    },
    [sendToGuest],
  )

  const loadHealthAndShell = useCallback(async () => {
    const epoch = currentGatewayEpoch()
    try {
      const h = await ctx.rest('/health')
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      if (h && typeof h === 'object') {
        setHealth({
          ok: Boolean(h.ok),
          platform: typeof h.platform === 'string' ? h.platform : '',
          appAvailable: Boolean(h.appAvailable),
        })
      }
    } catch {
      // Non-fatal
    }

    try {
      const res = await ctx.rest('/renderer-bootstrap')
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      const valid = validateBootstrapBundle(res)
      if (!valid.ok) {
        loadedBundleSigRef.current = null
        setShellError({
          code: valid.reason || 'renderer_not_shipped',
          message: 'Renderer bootstrap bundle is invalid or unavailable.',
        })
        return
      }
      const nextSig = getBundleSignature(res)
      if (
        isSameBundleSignature(loadedBundleSigRef.current, nextSig) &&
        guestReadyRef.current &&
        bootstrapCtrlRef.current
      ) {
        setShellError(null)
        if (activePathRef.current && modeRef.current === 'view') {
          const key = cacheKey(profileKeyRef.current, activePathRef.current)
          const scrollVal = scrollByKeyRef.current.get(key) ?? 0
          postRender({
            type: 'render',
            markdown: activeDocContentRef.current,
            path: activePathRef.current,
            theme: resolvedModeRef.current,
            commentingControls: true,
            frontMatter: true,
            preview: false,
            scroll: scrollVal,
            localImages: activeLocalImagesRef.current,
            revision: activeRevisionRef.current,
          })
        }
        return
      }
      const url = toBootstrapDataUrl(res.bootstrapHtml)
      bootstrapCtrlRef.current?.dispose()
      guestReadyRef.current = false
      const ctrl = createBootstrapController({
        getFrameWindow: () => frameRef.current?.contentWindow ?? null,
        postToFrame: (payload) => {
          frameRef.current?.contentWindow?.postMessage(payload, '*')
        },
        onStateChange: (next) => {
          setBootstrapState(next)
          if (next.phase === 'loading') {
            guestReadyRef.current = false
          } else if (next.phase === 'failed') {
            guestReadyRef.current = false
            loadedBundleSigRef.current = null
            setShellError({
              code: next.code || 'bootstrap_failed',
              message: next.message || 'Sandboxed renderer bootstrap failed.',
            })
          }
        },
      })
      bootstrapCtrlRef.current = ctrl
      setShellError(null)
      // Ordering rule 1: start controller BEFORE setting frame src / bumping bootGen
      if (ctrl.start(res)) {
        loadedBundleSigRef.current = nextSig
        setBootstrapUrl(url)
        setBootGen((g) => g + 1)
      }
    } catch (err) {
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      const parsed = parseErrorPayload(err, 'Failed to load Imark renderer bootstrap.')
      setShellError(parsed)
    }
  }, [ctx, postRender])

  useEffect(() => {
    guestReadyRef.current = false
  }, [bootstrapUrl, bootGen])

  useEffect(() => {
    loadHealthAndShell()
    return () => {
      bootstrapCtrlRef.current?.dispose()
      bootstrapCtrlRef.current = null
    }
  }, [loadHealthAndShell])

  const loadDocument = useCallback(
    async (
      targetPath,
      {
        anchor = '',
        line = null,
        preserveScroll = true,
        silent = false,
        forceDraftReset = false,
        forceSwitch = false,
      } = {},
    ) => {
      const trimmed = typeof targetPath === 'string' ? targetPath.trim() : ''
      if (!trimmed) return

      const isSameFile = Boolean(
        activePathRef.current &&
          (trimmed === activePathRef.current ||
            (activeCanonicalRef.current && trimmed === activeCanonicalRef.current)),
      )

      if (activePathRef.current && !isSameFile && !forceSwitch && isDirtyRef.current) {
        setPendingFileSwitch({
          path: trimmed,
          anchor: anchor || '',
          line: Number.isInteger(line) && line >= 1 ? line : null,
          preserveScroll,
        })
        return
      }

      const epoch = currentGatewayEpoch()
      const capturedProfile = profileKeyRef.current

      if (!silent) setLoading(true)
      try {
        const res = await ctx.rest('/doc/read', {
          method: 'POST',
          body: { path: trimmed },
        })
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile) return

        // Re-check dirty switch guard in case user edited while /doc/read was in flight
        const canonical = typeof res.canonicalPath === 'string' ? res.canonicalPath : ''
        const resolvedSameFile = Boolean(
          activePathRef.current &&
            (trimmed === activePathRef.current ||
              (activeCanonicalRef.current &&
                (trimmed === activeCanonicalRef.current || canonical === activeCanonicalRef.current))),
        )
        if (activePathRef.current && !resolvedSameFile && !forceSwitch && isDirtyRef.current) {
          setPendingFileSwitch({
            path: trimmed,
            anchor: anchor || '',
            line: Number.isInteger(line) && line >= 1 ? line : null,
            preserveScroll,
          })
          return
        }

        // Never overwrite base stamp/content of a dirty source draft on same-file reload unless forced
        if (resolvedSameFile && !forceDraftReset && sourceDirtyRef.current) {
          if (!isSameStamp(res.stamp, activeStampRef.current)) {
            setDeferredReload({ reason: 'reload', detectedAt: Date.now() })
          } else {
            const content = typeof res.content === 'string' ? res.content : ''
            const nextNotes = Array.isArray(res.notes) ? res.notes : []
            const nextImages = isPlainObject(res.localImages) ? res.localImages : {}
            setDocContent(content)
            setNotes(nextNotes)
            setLocalImages(nextImages)
          }
          return
        }

        const content = typeof res.content === 'string' ? res.content : ''
        const stamp = res.stamp || null
        const nextNotes = Array.isArray(res.notes) ? res.notes : []
        const nextImages = isPlainObject(res.localImages) ? res.localImages : {}
        const revision = buildRevision(stamp)

        const key = cacheKey(capturedProfile, trimmed)
        const cachedScroll = scrollByKeyRef.current.get(key) ?? 0
        const scrollVal = preserveScroll ? cachedScroll : 0

        profileDocCache.set(key, {
          canonicalPath: canonical,
          content,
          stamp,
          notes: nextNotes,
          localImages: nextImages,
          scroll: scrollVal,
        })
        ctx.storage?.set?.(`lastPath:${capturedProfile}`, trimmed)

        activeCanonicalRef.current = canonical
        setActivePath(trimmed)
        setPathInput(trimmed)
        setDocContent(content)
        setDocStamp(stamp)
        setNotes(nextNotes)
        setLocalImages(nextImages)
        setDocActiveReview(isPlainObject(res.activeReview) ? res.activeReview : null)
        runtime?.setActiveDoc?.(trimmed, canonical)
        if (isPlainObject(res.activeReview)) {
          void runtime?.refreshPendingReviews?.()
        }
        setDocError(null)
        setDeferredReload(null)
        setPendingFileSwitch(null)
        if (!resolvedSameFile) {
          setStaleConflict(null)
        } else if (forceDraftReset) {
          setStaleConflict(null)
        }

        if (forceDraftReset || !sourceDirtyRef.current || !resolvedSameFile) {
          setDraftSource(content)
          setSourceDirty(false)
        }

        if (Number.isInteger(line) && line >= 1) {
          pendingScrollLineRef.current = line - 1
        } else {
          pendingScrollLineRef.current = null
        }

        if (modeRef.current === 'view') {
          postRender({
            type: 'render',
            markdown: content,
            path: trimmed,
            theme: resolvedModeRef.current,
            commentingControls: true,
            frontMatter: true,
            preview: false,
            scroll: scrollVal,
            anchor: anchor || undefined,
            localImages: nextImages,
            revision,
          })
        }
      } catch (err) {
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile) return
        const parsed = parseErrorPayload(err, 'Failed to read Markdown document.')
        setDocError(parsed)
      } finally {
        if (!silent) setLoading(false)
      }
    },
    [ctx, postRender],
  )

  // Restore profile-scoped cache when profile or gatewayActivationEpoch changes
  const activeEpoch = currentGatewayEpoch()
  useEffect(() => {
    const prevProfile = prevProfileEffectRef.current
    const profileChanged = prevProfile !== profileKey
    prevProfileEffectRef.current = profileKey
    const epochChanged = lastEpochRef.current !== activeEpoch

    let savedPrevDraft = null
    if ((profileChanged || epochChanged) && sourceDirtyRef.current && activePathRef.current) {
      savedPrevDraft = {
        profile: prevProfile,
        path: activePathRef.current,
        canonicalPath: activeCanonicalRef.current,
        docContent: activeDocContentRef.current,
        localImages: activeLocalImagesRef.current,
        draftSource: draftSourceRef.current,
        stamp: activeStampRef.current,
        mode: modeRef.current,
      }
      dirtyDraftsRef.current.set(cacheKey(prevProfile, activePathRef.current), savedPrevDraft)
    }

    if (epochChanged) {
      lastEpochRef.current = activeEpoch
      profileDocCache.clear()
      loadHealthAndShell()
    }

    const savedPath = ctx.storage?.get?.(`lastPath:${profileKey}`, '') || ''
    const targetDraftKey = savedPath ? cacheKey(profileKey, savedPath) : null
    const preservedTargetDraft = targetDraftKey ? dirtyDraftsRef.current.get(targetDraftKey) : null

    if (preservedTargetDraft) {
      dirtyDraftsRef.current.delete(targetDraftKey)
      if (!profileChanged && savedPath === activePathRef.current && sourceDirtyRef.current) {
        // Same profile & same file with active dirty draft: preserve live draft, stamp, and pendingFileSwitch
        return
      }
      setPathInput(savedPath)
      setPendingFileSwitch(null)
      activeCanonicalRef.current = preservedTargetDraft.canonicalPath || ''
      activePathRef.current = savedPath
      activeStampRef.current = preservedTargetDraft.stamp
      activeDocContentRef.current = preservedTargetDraft.docContent || ''
      activeLocalImagesRef.current = preservedTargetDraft.localImages || {}
      setActivePath(savedPath)
      setDocContent(preservedTargetDraft.docContent || '')
      setDocStamp(preservedTargetDraft.stamp)
      setLocalImages(preservedTargetDraft.localImages || {})
      setDraftSource(preservedTargetDraft.draftSource)
      draftSourceRef.current = preservedTargetDraft.draftSource
      setSourceDirty(true)
      sourceDirtyRef.current = true
      setMode(preservedTargetDraft.mode || 'edit')
      setStaleConflict(null)
      setDocError(null)
      loadDocument(savedPath, { preserveScroll: true, forceSwitch: true, forceDraftReset: false })
      return
    }

    setPathInput(savedPath)
    setPendingFileSwitch(null)
    if (profileChanged && savedPrevDraft) {
      setStaleConflict({
        action: 'profileSwitch',
        message: `Unsaved source edits in ${savedPrevDraft.path} (${savedPrevDraft.profile}) were preserved. Switch back to ${savedPrevDraft.profile} to resume editing, or copy your draft below.`,
        body: savedPrevDraft.draftSource,
      })
    } else if (profileChanged) {
      setStaleConflict(null)
    }

    if (savedPath) {
      const cached = !epochChanged ? profileDocCache.get(cacheKey(profileKey, savedPath)) : null
      if (cached) {
        activeCanonicalRef.current = cached.canonicalPath || ''
        setActivePath(savedPath)
        setDocContent(cached.content)
        setDocStamp(cached.stamp)
        setNotes(cached.notes)
        setLocalImages(cached.localImages || {})
        setDraftSource(cached.content)
        setSourceDirty(false)
        setDocError(null)
        postRender({
          type: 'render',
          markdown: cached.content,
          path: savedPath,
          theme: resolvedModeRef.current,
          commentingControls: true,
          frontMatter: true,
          preview: false,
          scroll: cached.scroll ?? 0,
          localImages: cached.localImages || {},
          revision: buildRevision(cached.stamp),
        })
      } else {
        loadDocument(savedPath, { preserveScroll: true, forceSwitch: true, forceDraftReset: true })
      }
    } else {
      activeCanonicalRef.current = ''
      setActivePath('')
      setDocContent('')
      setDocStamp(null)
      setNotes([])
      setLocalImages({})
      setDraftSource('')
      setSourceDirty(false)
      setDocError(null)
    }
  }, [profileKey, activeEpoch]) // eslint-disable-line react-hooks/exhaustive-deps

  // Sync theme changes to guest
  useEffect(() => {
    if (guestReadyRef.current && activePathRef.current) {
      sendToGuest({ type: 'setTheme', theme: resolvedMode })
    }
  }, [resolvedMode, sendToGuest])

  const checkExternalChange = useCallback(
    async (reason) => {
      const currentPath = activePathRef.current
      if (!currentPath) return
      if (reason === 'poll' && !isPaneVisibleNow()) return

      const epoch = currentGatewayEpoch()
      if (epoch !== null && lastEpochRef.current !== epoch) {
        lastEpochRef.current = epoch
        profileDocCache.clear()
        loadHealthAndShell()
        if (!isDirtyRef.current) {
          loadDocument(currentPath, { preserveScroll: true, forceSwitch: true })
        }
        return
      }

      const capturedProfile = profileKeyRef.current
      try {
        // Cheap stamp check first (avoids re-reading up to 20MB of localImages every poll)
        const statRes = await ctx.rest('/doc/stat', {
          method: 'POST',
          body: { path: currentPath },
        })
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile || activePathRef.current !== currentPath) return
        if (typeof statRes?.canonicalPath === 'string' && statRes.canonicalPath) {
          activeCanonicalRef.current = statRes.canonicalPath
        }
        if (isSameStamp(statRes?.stamp, activeStampRef.current)) return

        if (isDirtyRef.current) {
          setDeferredReload({ reason, detectedAt: Date.now() })
          return
        }

        const res = await ctx.rest('/doc/read', {
          method: 'POST',
          body: { path: currentPath },
        })
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile || activePathRef.current !== currentPath) return
        if (isSameStamp(res.stamp, activeStampRef.current)) return

        if (isDirtyRef.current) {
          setDeferredReload({ reason, detectedAt: Date.now() })
          return
        }

        const canonical = typeof res.canonicalPath === 'string' ? res.canonicalPath : activeCanonicalRef.current
        const content = typeof res.content === 'string' ? res.content : ''
        const stamp = res.stamp || null
        const nextNotes = Array.isArray(res.notes) ? res.notes : []
        const nextImages = isPlainObject(res.localImages) ? res.localImages : {}
        const key = cacheKey(capturedProfile, currentPath)
        const scrollVal = scrollByKeyRef.current.get(key) ?? 0

        profileDocCache.set(key, {
          canonicalPath: canonical,
          content,
          stamp,
          notes: nextNotes,
          localImages: nextImages,
          scroll: scrollVal,
        })

        activeCanonicalRef.current = canonical
        setDocContent(content)
        setDocStamp(stamp)
        setNotes(nextNotes)
        setLocalImages(nextImages)
        setDraftSource(content)
        setDeferredReload(null)

        if (modeRef.current === 'view') {
          postRender({
            type: 'render',
            markdown: content,
            path: currentPath,
            theme: resolvedModeRef.current,
            commentingControls: true,
            frontMatter: true,
            preview: false,
            scroll: scrollVal,
            localImages: nextImages,
            revision: buildRevision(stamp),
          })
        }
      } catch {
        // Polling failure is non-fatal
      }
    },
    [ctx, loadDocument, loadHealthAndShell, postRender],
  )

  // Consume pending open requests from directive cards / review.opened / palette
  const runtimeState = runtime?.getState?.() || {
    reviews: [],
    deliveries: [],
    decidingNonce: null,
    pendingOpenDoc: null,
  }
  useEffect(() => {
    const req = runtime?.consumePendingOpenDoc?.()
    if (req && req.path) {
      void loadDocument(req.path, { preserveScroll: false, line: req.line })
    }
  }, [runtime, runtimeState.pendingOpenDoc, loadDocument])

  useEffect(() => {
    void runtime?.refreshPendingReviews?.()
  }, [runtime, profileKey, activeEpoch])

  // Trigger a check immediately when pane becomes visible again
  useEffect(() => {
    const wasVisible = prevPaneVisibleRef.current
    prevPaneVisibleRef.current = paneVisible
    if (!wasVisible && paneVisible && activePathRef.current) {
      checkExternalChange('visibility')
    }
  }, [paneVisible, checkExternalChange])

  // Flush deferred reload once editing becomes clean
  useEffect(() => {
    if (!guestComposer.dirty && !sourceDirty && deferredReload && !staleConflict) {
      checkExternalChange('deferred-flush')
    }
  }, [guestComposer.dirty, sourceDirty, deferredReload, staleConflict, checkExternalChange])

  // Subscribe to plugin.imark.file.changed & plugin.imark.file.opened
  useEffect(() => {
    const offChanged = ctx.onEvent('plugin.imark.file.changed', (ev) => {
      const evPath = ev?.payload?.path
      const cur = activePathRef.current
      const canon = activeCanonicalRef.current
      if (!cur) return
      if (
        typeof evPath === 'string' &&
        evPath !== cur &&
        (!canon || evPath !== canon) &&
        !cur.endsWith(`/${evPath}`)
      ) {
        return
      }
      checkExternalChange('event')
    })

    const offOpened = ctx.onEvent('plugin.imark.file.opened', (ev) => {
      const evPath = ev?.payload?.path
      const evLine = Number.isInteger(ev?.payload?.line) && ev.payload.line >= 1 ? ev.payload.line : null
      if (typeof evPath === 'string' && evPath.trim()) {
        loadDocument(evPath.trim(), { preserveScroll: false, line: evLine })
      }
    })

    return () => {
      offChanged?.()
      offOpened?.()
    }
  }, [ctx, checkExternalChange, loadDocument])

  // Safe polling fallback for remote clients and external edits
  useEffect(() => {
    const stop = ctx.setInterval(() => {
      if (activePathRef.current && isPaneVisibleNow()) {
        checkExternalChange('poll')
      }
    }, POLL_INTERVAL_MS)
    return () => stop?.()
  }, [ctx, checkExternalChange])

  // Handle Guest -> Host postMessage
  useEffect(() => {
    const onMessage = async (event) => {
      const cw = frameRef.current?.contentWindow
      if (!cw || event.source !== cw) return

      if (bootstrapCtrlRef.current?.handleMessage(event)) {
        return
      }

      const validated = validateGuestMessage(event.data)
      if (!validated.ok) return
      if (validated.ignore) return

      const msg = validated.msg
      const currentPath = activePathRef.current
      const currentStamp = activeStampRef.current
      const currentRev = activeRevisionRef.current

      switch (msg.type) {
        case 'ready': {
          guestReadyRef.current = true
          if (pendingRenderRef.current) {
            const payload = pendingRenderRef.current
            pendingRenderRef.current = null
            sendToGuest(payload)
          } else if (activePathRef.current && modeRef.current === 'view') {
            const key = cacheKey(profileKeyRef.current, activePathRef.current)
            const scrollVal = scrollByKeyRef.current.get(key) ?? 0
            sendToGuest({
              type: 'render',
              markdown: activeDocContentRef.current,
              path: activePathRef.current,
              theme: resolvedModeRef.current,
              commentingControls: true,
              frontMatter: true,
              preview: false,
              scroll: scrollVal,
              localImages: activeLocalImagesRef.current,
              revision: activeRevisionRef.current,
            })
          }
          break
        }
        case 'rendered': {
          if (pendingScrollLineRef.current !== null) {
            const line = pendingScrollLineRef.current
            pendingScrollLineRef.current = null
            sendToGuest({ type: 'scrollToLine', line })
          }
          break
        }
        case 'toc': {
          setTocItems(msg.items)
          break
        }
        case 'find': {
          setFindState({ count: msg.count, index: msg.index })
          break
        }
        case 'scrolled': {
          if (currentPath) {
            scrollByKeyRef.current.set(cacheKey(profileKeyRef.current, currentPath), msg.y)
          }
          break
        }
        case 'composer': {
          setGuestComposer({ open: msg.open, dirty: msg.dirty })
          break
        }
        case 'openExternal': {
          await ctx.os?.openExternal?.(msg.url)
          break
        }
        case 'openLocal': {
          if (!currentPath) break
          const resolved = resolveRelativeDocPath(currentPath, msg.path, { requireMdExt: true })
          if (!resolved) {
            setActionStatus({ kind: 'error', message: 'Blocked unsafe local link path.' })
            break
          }
          await loadDocument(resolved, { anchor: msg.anchor, preserveScroll: false })
          break
        }
        case 'openWiki': {
          if (!currentPath) break
          const resolved = resolveRelativeDocPath(currentPath, msg.target, { defaultMdExt: true })
          if (!resolved) {
            setActionStatus({ kind: 'error', message: 'Blocked unsafe wikilink target.' })
            break
          }
          await loadDocument(resolved, { preserveScroll: false })
          break
        }
        case 'task': {
          if (!currentPath || !currentStamp) break
          if (msg.revision !== currentRev) {
            setStaleConflict({
              action: 'task',
              message: 'Document changed on disk before task checkbox toggle. Reload to continue.',
              body: '',
            })
            break
          }
          const epoch = currentGatewayEpoch()
          const capturedProfile = profileKeyRef.current
          try {
            await ctx.rest('/task/toggle', {
              method: 'POST',
              body: {
                path: currentPath,
                line: msg.line,
                checked: msg.checked,
                stamp: currentStamp,
              },
            })
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            await loadDocument(currentPath, { preserveScroll: true, silent: true })
          } catch (err) {
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            const parsed = parseErrorPayload(err, 'Failed to toggle task.')
            if (parsed.code === 'file_changed' || parsed.status === 409) {
              setStaleConflict({
                action: 'task',
                message: 'Document changed on disk before task toggle.',
                body: '',
              })
            } else {
              setActionStatus({ kind: 'error', message: parsed.message })
            }
          }
          break
        }
        case 'commentInsert': {
          if (!currentPath || !currentStamp) break
          if (msg.revision !== currentRev) {
            setStaleConflict({
              action: 'commentInsert',
              message: 'Document changed on disk while composing your note. Your draft was preserved.',
              body: msg.body,
            })
            break
          }
          const epoch = currentGatewayEpoch()
          const capturedProfile = profileKeyRef.current
          try {
            await ctx.rest('/comment/insert', {
              method: 'POST',
              body: {
                path: currentPath,
                quote: msg.quote,
                body: msg.body,
                color: msg.color,
                afterLine: msg.afterLine,
                occurrence: msg.occurrence,
                scope: msg.scope,
                stamp: currentStamp,
              },
            })
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            await loadDocument(currentPath, { preserveScroll: true, silent: true })
          } catch (err) {
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            const parsed = parseErrorPayload(err, 'Failed to insert note.')
            if (parsed.code === 'file_changed' || parsed.status === 409) {
              setStaleConflict({
                action: 'commentInsert',
                message: 'Document changed on disk while inserting note. Your draft was preserved.',
                body: msg.body,
              })
            } else {
              setActionStatus({ kind: 'error', message: parsed.message })
            }
          }
          break
        }
        case 'commentUpdate': {
          if (!currentPath || !currentStamp) break
          if (msg.revision !== currentRev) {
            setStaleConflict({
              action: 'commentUpdate',
              message: 'Document changed on disk while editing your note. Your draft was preserved.',
              body: msg.body,
            })
            break
          }
          const epoch = currentGatewayEpoch()
          const capturedProfile = profileKeyRef.current
          try {
            await ctx.rest('/comment/update', {
              method: 'POST',
              body: {
                path: currentPath,
                start: msg.start,
                end: msg.end,
                body: msg.body,
                color: msg.color,
                stamp: currentStamp,
              },
            })
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            await loadDocument(currentPath, { preserveScroll: true, silent: true })
          } catch (err) {
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            const parsed = parseErrorPayload(err, 'Failed to update note.')
            if (parsed.code === 'file_changed' || parsed.status === 409) {
              setStaleConflict({
                action: 'commentUpdate',
                message: 'Document changed on disk while updating note. Your draft was preserved.',
                body: msg.body,
              })
            } else {
              setActionStatus({ kind: 'error', message: parsed.message })
            }
          }
          break
        }
        case 'commentRemove': {
          if (!currentPath || !currentStamp) break
          if (msg.revision !== currentRev) {
            setStaleConflict({
              action: 'commentRemove',
              message: 'Document changed on disk before note deletion. Reload to continue.',
              body: '',
            })
            break
          }
          const epoch = currentGatewayEpoch()
          const capturedProfile = profileKeyRef.current
          try {
            await ctx.rest('/comment/remove', {
              method: 'POST',
              body: {
                path: currentPath,
                start: msg.start,
                end: msg.end,
                stamp: currentStamp,
              },
            })
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            await loadDocument(currentPath, { preserveScroll: true, silent: true })
          } catch (err) {
            if (epoch !== null && currentGatewayEpoch() !== epoch) break
            if (profileKeyRef.current !== capturedProfile) break
            const parsed = parseErrorPayload(err, 'Failed to remove note.')
            if (parsed.code === 'file_changed' || parsed.status === 409) {
              setStaleConflict({
                action: 'commentRemove',
                message: 'Document changed on disk before note deletion.',
                body: '',
              })
            } else {
              setActionStatus({ kind: 'error', message: parsed.message })
            }
          }
          break
        }
        default:
          break
      }
    }

    const dispose = ctx.addEventListener(window, 'message', onMessage)
    return () => dispose?.()
  }, [ctx, loadDocument, sendToGuest])

  const handleResolveNote = useCallback(
    async (line) => {
      if (!activePath || !docStamp) return
      const epoch = currentGatewayEpoch()
      const capturedProfile = profileKeyRef.current
      try {
        await ctx.rest('/comment/resolve', {
          method: 'POST',
          body: {
            path: activePath,
            lines: [line],
            stamp: docStamp,
          },
        })
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile) return
        await loadDocument(activePath, { preserveScroll: true, silent: true })
      } catch (err) {
        if (epoch !== null && currentGatewayEpoch() !== epoch) return
        if (profileKeyRef.current !== capturedProfile) return
        const parsed = parseErrorPayload(err, 'Failed to resolve note.')
        if (parsed.code === 'file_changed' || parsed.status === 409) {
          setStaleConflict({
            action: 'commentResolve',
            message: 'Document changed on disk before resolving note.',
            body: '',
          })
        } else {
          setActionStatus({ kind: 'error', message: parsed.message })
        }
      }
    },
    [activePath, ctx, docStamp, loadDocument],
  )

  const handleSaveSource = useCallback(async () => {
    if (!activePath || !docStamp) return false
    const epoch = currentGatewayEpoch()
    const capturedProfile = profileKeyRef.current
    try {
      const res = await ctx.rest('/doc/save', {
        method: 'POST',
        body: {
          path: activePath,
          text: draftSourceRef.current,
          stamp: docStamp,
        },
      })
      if (epoch !== null && currentGatewayEpoch() !== epoch) return false
      if (profileKeyRef.current !== capturedProfile) return false
      setSourceDirty(false)
      sourceDirtyRef.current = false
      setStaleConflict(null)
      setActionStatus({ kind: 'info', message: 'Saved.' })
      if (res?.stamp) {
        setDocStamp(res.stamp)
      }
      await loadDocument(activePath, { preserveScroll: true, silent: true, forceDraftReset: true })
      return true
    } catch (err) {
      if (epoch !== null && currentGatewayEpoch() !== epoch) return false
      if (profileKeyRef.current !== capturedProfile) return false
      const parsed = parseErrorPayload(err, 'Failed to save document.')
      if (parsed.code === 'file_changed' || parsed.status === 409) {
        setStaleConflict({
          action: 'docSave',
          message:
            'Document changed on disk. Your source edits are preserved — copy your draft and reload from disk.',
          body: draftSourceRef.current,
        })
      } else {
        setActionStatus({ kind: 'error', message: parsed.message })
      }
      return false
    }
  }, [activePath, ctx, docStamp, loadDocument])

  const handleSaveAndSwitch = useCallback(async () => {
    if (!pendingFileSwitch) return
    const next = pendingFileSwitch
    const ok = await handleSaveSource()
    if (ok) {
      setPendingFileSwitch(null)
      await loadDocument(next.path, {
        anchor: next.anchor,
        line: next.line,
        preserveScroll: next.preserveScroll,
        forceDraftReset: true,
        forceSwitch: true,
      })
    }
  }, [handleSaveSource, loadDocument, pendingFileSwitch])

  const handleDiscardAndSwitch = useCallback(async () => {
    if (!pendingFileSwitch) return
    const next = pendingFileSwitch
    setSourceDirty(false)
    sourceDirtyRef.current = false
    setPendingFileSwitch(null)
    setDeferredReload(null)
    setStaleConflict(null)
    await loadDocument(next.path, {
      anchor: next.anchor,
      line: next.line,
      preserveScroll: next.preserveScroll,
      forceDraftReset: true,
      forceSwitch: true,
    })
  }, [loadDocument, pendingFileSwitch])

  const handleDiscardAndReload = useCallback(async () => {
    if (!activePath) return
    setSourceDirty(false)
    sourceDirtyRef.current = false
    setDeferredReload(null)
    setStaleConflict(null)
    await loadDocument(activePath, {
      preserveScroll: true,
      forceDraftReset: true,
      forceSwitch: true,
    })
  }, [activePath, loadDocument])

  const handleUndo = useCallback(async () => {
    if (!activePath || !docStamp || isDirtyRef.current) return
    const epoch = currentGatewayEpoch()
    const capturedProfile = profileKeyRef.current
    try {
      await ctx.rest('/doc/undo', {
        method: 'POST',
        body: { path: activePath, stamp: docStamp },
      })
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      if (profileKeyRef.current !== capturedProfile) return
      setActionStatus({ kind: 'info', message: 'Reverted last change.' })
      await loadDocument(activePath, { preserveScroll: true, silent: true, forceDraftReset: true })
    } catch (err) {
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      if (profileKeyRef.current !== capturedProfile) return
      const parsed = parseErrorPayload(err, 'Undo failed.')
      if (parsed.code === 'file_changed' || parsed.status === 409) {
        if (parsed.code === 'undo_empty') {
          setActionStatus({ kind: 'info', message: 'Nothing to undo.' })
        } else {
          setStaleConflict({
            action: 'docUndo',
            message: 'Document changed on disk before undo.',
            body: '',
          })
        }
      } else {
        setActionStatus({ kind: 'error', message: parsed.message })
      }
    }
  }, [activePath, ctx, docStamp, loadDocument])

  const handleOpenInApp = useCallback(async () => {
    if (!activePath) return
    if (!health.appAvailable) {
      setActionStatus({ kind: 'error', message: 'Imark.app is not installed on this Mac.' })
      return
    }
    const epoch = currentGatewayEpoch()
    try {
      await ctx.rest('/app/open', {
        method: 'POST',
        body: { path: activePath },
      })
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      setActionStatus({ kind: 'info', message: 'Opened in Imark.app.' })
    } catch (err) {
      if (epoch !== null && currentGatewayEpoch() !== epoch) return
      const parsed = parseErrorPayload(err, 'Failed to open Imark.app.')
      setActionStatus({ kind: 'error', message: parsed.message })
    }
  }, [activePath, ctx, health.appAvailable])

  const toggleMode = useCallback(() => {
    if (mode === 'view') {
      if (!sourceDirtyRef.current) {
        setDraftSource(docContent)
        setSourceDirty(false)
      }
      setMode('edit')
    } else {
      setMode('view')
      if (activePath) {
        const key = cacheKey(profileKeyRef.current, activePath)
        const scrollVal = scrollByKeyRef.current.get(key) ?? 0
        postRender({
          type: 'render',
          markdown: docContent,
          path: activePath,
          theme: resolvedMode,
          commentingControls: true,
          frontMatter: true,
          preview: false,
          scroll: scrollVal,
          localImages,
          revision: buildRevision(docStamp),
        })
      }
    }
  }, [activePath, docContent, docStamp, localImages, mode, postRender, resolvedMode])

  const toggleReviewing = useCallback(() => {
    const next = !reviewing
    setReviewing(next)
    sendToGuest({ type: 'setReviewing', enabled: next })
  }, [reviewing, sendToGuest])

  const handleKeyDown = useCallback(
    (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'f') {
        e.preventDefault()
        setFindOpen(true)
      } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's' && mode === 'edit' && sourceDirty) {
        e.preventDefault()
        handleSaveSource()
      } else if (e.key === 'Escape' && findOpen) {
        e.preventDefault()
        setFindOpen(false)
        setFindQuery('')
        sendToGuest({ type: 'findClear' })
      }
    },
    [findOpen, handleSaveSource, mode, sendToGuest, sourceDirty],
  )

  const isDirty = Boolean(guestComposer.dirty || sourceDirty)

  const unresolvedCount = useMemo(
    () => notes.filter((n) => !n.resolved).length,
    [notes],
  )

  const activeReviewForDoc =
    runtime?.getActiveReviewForDoc?.(activePath, activeCanonicalRef.current) ||
    (docActiveReview &&
    (!activeCanonicalRef.current ||
      !docActiveReview.canonicalPath ||
      docActiveReview.canonicalPath === activeCanonicalRef.current)
      ? docActiveReview
      : null)

  const pendingDeliveries = runtimeState.deliveries.filter(
    (d) => d.status === 'submit_failed' || d.status === 'ambiguous' || d.status === 'missing_session',
  )

  const handleReviewDecision = useCallback(
    async (decision) => {
      if (!activeReviewForDoc || !runtime?.decideReview) return
      const res = await runtime.decideReview(activeReviewForDoc, decision)
      if (!res?.ok && res?.error) {
        setActionStatus({ kind: 'error', message: res.error })
      }
    },
    [activeReviewForDoc, runtime],
  )

  const frameTitle = activePath ? `Imark: ${activePath}` : 'Imark Document'

  return jsxs('div', {
    style: STYLES.root,
    onKeyDown: handleKeyDown,
    tabIndex: -1,
    'data-testid': 'imark-pane',
    children: [
      jsxs('div', {
        style: STYLES.header,
        children: [
          jsxs('form', {
            style: STYLES.pathRow,
            onSubmit: (e) => {
              e.preventDefault()
              loadDocument(pathInput, { preserveScroll: false })
            },
            children: [
              jsx(Input, {
                value: pathInput,
                onChange: (e) => setPathInput(e.target.value),
                placeholder: 'Path to .md file…',
                'aria-label': 'Markdown file path',
                style: { flex: 1 },
              }),
              jsx(Button, {
                type: 'submit',
                variant: 'secondary',
                size: 'sm',
                disabled: loading || !pathInput.trim(),
                children: loading ? 'Loading…' : 'Open',
              }),
            ],
          }),
          jsxs('div', {
            style: STYLES.toolbarRow,
            children: [
              jsx(Button, {
                variant: mode === 'edit' ? 'primary' : 'ghost',
                size: 'sm',
                onClick: toggleMode,
                disabled: !activePath,
                title: mode === 'view' ? 'Edit Markdown source' : 'View rendered document',
                'aria-label': mode === 'view' ? 'Pencil source mode' : 'Eye reader mode',
                children: jsxs(Fragment, {
                  children: [
                    jsx(Codicon, { name: mode === 'view' ? 'edit' : 'eye' }),
                    mode === 'view' ? ' Source' : ' Reader',
                  ],
                }),
              }),
              jsx(Button, {
                variant: reviewing ? 'secondary' : 'ghost',
                size: 'sm',
                onClick: toggleReviewing,
                disabled: !activePath || mode !== 'view',
                'aria-pressed': reviewing,
                title: 'Show all notes in place',
                children: `Show All (${unresolvedCount})`,
              }),
              jsx(Button, {
                variant: 'ghost',
                size: 'sm',
                onClick: () => sendToGuest({ type: 'stepNote', delta: -1 }),
                disabled: !activePath || mode !== 'view' || notes.length === 0,
                'aria-label': 'Previous note',
                title: 'Previous note',
                children: jsx(Codicon, { name: 'chevron-up' }),
              }),
              jsx(Button, {
                variant: 'ghost',
                size: 'sm',
                onClick: () => sendToGuest({ type: 'stepNote', delta: 1 }),
                disabled: !activePath || mode !== 'view' || notes.length === 0,
                'aria-label': 'Next note',
                title: 'Next note',
                children: jsx(Codicon, { name: 'chevron-down' }),
              }),
              jsx(Button, {
                variant: notesOpen ? 'secondary' : 'ghost',
                size: 'sm',
                onClick: () => setNotesOpen((v) => !v),
                disabled: !activePath,
                'aria-pressed': notesOpen,
                children: jsxs(Fragment, {
                  children: [
                    'Notes ',
                    jsx(Badge, { children: String(notes.length) }),
                  ],
                }),
              }),
              jsx(Button, {
                variant: outlineOpen ? 'secondary' : 'ghost',
                size: 'sm',
                onClick: () => setOutlineOpen((v) => !v),
                disabled: !activePath || mode !== 'view',
                'aria-pressed': outlineOpen,
                children: 'Outline',
              }),
              jsx(Button, {
                variant: findOpen ? 'secondary' : 'ghost',
                size: 'sm',
                onClick: () => {
                  if (findOpen) {
                    setFindOpen(false)
                    setFindQuery('')
                    sendToGuest({ type: 'findClear' })
                  } else {
                    setFindOpen(true)
                  }
                },
                disabled: !activePath || mode !== 'view',
                'aria-label': 'Find in document',
                title: 'Find in document (Cmd/Ctrl+F from the pane toolbar)',
                children: 'Find',
              }),
              jsx(Button, {
                variant: 'ghost',
                size: 'sm',
                onClick: handleUndo,
                disabled: !activePath || isDirty,
                title: isDirty
                  ? 'Save or discard unsaved edits before undoing'
                  : 'Undo last document mutation',
                children: 'Undo',
              }),
              health.platform === 'darwin' &&
                jsx(Button, {
                  variant: 'ghost',
                  size: 'sm',
                  onClick: handleOpenInApp,
                  disabled: !activePath || !health.appAvailable,
                  title: health.appAvailable
                    ? 'Open in Imark.app'
                    : 'Imark.app is not installed',
                  children: health.appAvailable ? 'Open in Imark.app' : 'Imark.app unavailable',
                }),
              activeReviewForDoc &&
                activeReviewForDoc.status === 'pending' &&
                jsxs(Fragment, {
                  children: [
                    jsx(Button, {
                      variant: 'primary',
                      size: 'sm',
                      'data-testid': 'imark-approve-btn',
                      disabled: runtimeState.decidingNonce === activeReviewForDoc.nonce,
                      onClick: () => void handleReviewDecision('approve'),
                      children:
                        runtimeState.decidingNonce === activeReviewForDoc.nonce ? 'Approving…' : 'Approve',
                    }),
                    jsx(Button, {
                      variant: 'secondary',
                      size: 'sm',
                      'data-testid': 'imark-send-back-btn',
                      disabled: runtimeState.decidingNonce === activeReviewForDoc.nonce,
                      onClick: () => void handleReviewDecision('request-changes'),
                      children:
                        runtimeState.decidingNonce === activeReviewForDoc.nonce ? 'Sending…' : 'Send Back',
                    }),
                  ],
                }),
              isDirty &&
                jsxs('span', {
                  style: { display: 'inline-flex', alignItems: 'center', gap: '4px', marginLeft: 'auto', color: 'var(--ui-text-secondary)' },
                  children: [jsx(StatusDot, { tone: 'warning' }), 'Editing'],
                }),
            ],
          }),
        ],
      }),

      pendingDeliveries.map((delivery) =>
        jsxs(
          'div',
          {
            style: STYLES.conflictBanner,
            role: 'alert',
            'data-testid': 'imark-delivery-banner',
            children: [
              jsx('strong', {
                children:
                  delivery.error ||
                  'Review decision could not be delivered to the target chat session.',
              }),
              jsxs('div', {
                style: { display: 'flex', gap: '6px', flexWrap: 'wrap' },
                children: [
                  (delivery.status === 'submit_failed' || delivery.status === 'ambiguous') &&
                    jsx(Button, {
                      variant: 'primary',
                      size: 'sm',
                      'data-testid': 'imark-delivery-retry-btn',
                      onClick: () =>
                        void runtime?.attemptSubmitAndAck?.(delivery.payload, { userInitiated: true }),
                      children:
                        delivery.status === 'ambiguous' ? 'Retry Submit' : 'Retry',
                    }),
                  delivery.status === 'missing_session' &&
                    typeof delivery.payload?.formattedPrompt === 'string' &&
                    delivery.payload.formattedPrompt &&
                    jsx(Button, {
                      variant: 'secondary',
                      size: 'sm',
                      'data-testid': 'imark-delivery-copy-btn',
                      onClick: () => {
                        try {
                          void navigator?.clipboard?.writeText?.(delivery.payload.formattedPrompt)
                        } catch {
                          // Non-fatal
                        }
                      },
                      children: 'Copy prompt',
                    }),
                  jsx(Button, {
                    variant: 'secondary',
                    size: 'sm',
                    'data-testid': 'imark-delivery-ack-btn',
                    onClick: () => void runtime?.acknowledgeOnly?.(delivery.nonce),
                    children: 'Acknowledge Only',
                  }),
                  jsx(Button, {
                    variant: 'ghost',
                    size: 'sm',
                    'data-testid': 'imark-delivery-dismiss-btn',
                    onClick: () => runtime?.dismissDelivery?.(delivery.nonce),
                    children: 'Dismiss',
                  }),
                ],
              }),
            ],
          },
          `delivery-${delivery.nonce}`,
        ),
      ),

      jsxs('div', {
        children: [
          findOpen &&
            jsxs('div', {
          style: STYLES.findBar,
          'data-testid': 'imark-find-bar',
          children: [
            jsx(Input, {
              value: findQuery,
              onChange: (e) => {
                const q = e.target.value
                setFindQuery(q)
                if (q) sendToGuest({ type: 'find', query: q })
                else sendToGuest({ type: 'findClear' })
              },
              placeholder: 'Find in document…',
              'aria-label': 'Find query',
              style: { flex: 1 },
            }),
            jsx('span', {
              style: { color: 'var(--ui-text-secondary)', fontSize: '0.75rem' },
              children: `${findState.index}/${findState.count}`,
            }),
            jsx(Button, {
              variant: 'ghost',
              size: 'sm',
              onClick: () => sendToGuest({ type: 'findStep', delta: -1 }),
              'aria-label': 'Previous match',
              children: 'Prev',
            }),
            jsx(Button, {
              variant: 'ghost',
              size: 'sm',
              onClick: () => sendToGuest({ type: 'findStep', delta: 1 }),
              'aria-label': 'Next match',
              children: 'Next',
            }),
            jsx(Button, {
              variant: 'ghost',
              size: 'sm',
              onClick: () => {
                setFindOpen(false)
                setFindQuery('')
                sendToGuest({ type: 'findClear' })
              },
              'aria-label': 'Close find',
              children: 'Close',
            }),
          ],
        }),

      pendingFileSwitch &&
        jsxs('div', {
          style: STYLES.conflictBanner,
          role: 'alert',
          'data-testid': 'imark-pending-switch',
          children: [
            jsx('strong', {
              children: `Unsaved edits in ${activePath} — Save, Discard, or Keep editing before opening ${pendingFileSwitch.path}.`,
            }),
            jsxs('div', {
              style: { display: 'flex', gap: '6px', flexWrap: 'wrap' },
              children: [
                sourceDirty &&
                  jsx(Button, {
                    variant: 'primary',
                    size: 'sm',
                    onClick: handleSaveAndSwitch,
                    children: 'Save & Open',
                  }),
                jsx(Button, {
                  variant: 'secondary',
                  size: 'sm',
                  onClick: handleDiscardAndSwitch,
                  children: guestComposer.dirty
                    ? sourceDirty
                      ? 'Discard source & Open (note draft stays open)'
                      : 'Open anyway (note draft stays open)'
                    : 'Discard & Open',
                }),
                jsx(Button, {
                  variant: 'ghost',
                  size: 'sm',
                  onClick: () => setPendingFileSwitch(null),
                  children: 'Keep editing',
                }),
              ],
            }),
          ],
        }),

      deferredReload &&
        jsxs('div', {
          style: STYLES.banner,
          'data-testid': 'imark-deferred-banner',
          children: [
            jsx('span', {
              children: 'File changed on disk — re-render deferred while editing.',
            }),
            jsxs('div', {
              style: { display: 'flex', gap: '6px', flexWrap: 'wrap' },
              children: [
                jsx(Button, {
                  variant: 'secondary',
                  size: 'sm',
                  onClick: handleDiscardAndReload,
                  children: guestComposer.dirty
                    ? sourceDirty
                      ? 'Discard source & reload (note draft stays open)'
                      : 'Reload (note draft stays open)'
                    : 'Discard source draft & reload',
                }),
                jsx(Button, {
                  variant: 'ghost',
                  size: 'sm',
                  onClick: () => setDeferredReload(null),
                  children: 'Keep editing',
                }),
              ],
            }),
          ],
        }),

      staleConflict &&
        jsxs('div', {
          style: STYLES.conflictBanner,
          role: 'alert',
          'data-testid': 'imark-stale-conflict',
          children: [
            jsx('strong', { children: staleConflict.message }),
            staleConflict.body &&
              jsx('pre', {
                style: {
                  margin: 0,
                  padding: '6px',
                  backgroundColor: 'var(--ui-bg)',
                  border: '1px solid var(--ui-border)',
                  borderRadius: '4px',
                  maxHeight: '90px',
                  overflowY: 'auto',
                  whiteSpace: 'pre-wrap',
                },
                children: staleConflict.body,
              }),
            jsxs('div', {
              style: { display: 'flex', gap: '6px', flexWrap: 'wrap' },
              children: [
                staleConflict.body &&
                  jsx(Button, {
                    variant: 'secondary',
                    size: 'sm',
                    onClick: () => ctx.os?.writeClipboard?.(staleConflict.body),
                    children: 'Copy Draft',
                  }),
                staleConflict.action !== 'profileSwitch' &&
                  jsx(Button, {
                    variant: 'secondary',
                    size: 'sm',
                    onClick: () => {
                      setSourceDirty(false)
                      sourceDirtyRef.current = false
                      setStaleConflict(null)
                      loadDocument(activePath, {
                        preserveScroll: true,
                        forceDraftReset: true,
                        forceSwitch: true,
                      })
                    },
                    children: guestComposer.dirty
                      ? 'Reload From Disk (note draft stays open)'
                      : 'Reload From Disk',
                  }),
                jsx(Button, {
                  variant: 'ghost',
                  size: 'sm',
                  onClick: () => setStaleConflict(null),
                  children: 'Dismiss',
                }),
              ],
            }),
          ],
        }),

      actionStatus &&
        jsxs('div', {
          style: STYLES.banner,
          'data-testid': 'imark-action-status',
          children: [
            jsx('span', {
              style: {
                color: actionStatus.kind === 'error' ? 'var(--ui-danger)' : 'var(--ui-text-secondary)',
              },
              children: actionStatus.message,
            }),
            jsx(Button, {
              variant: 'ghost',
              size: 'sm',
              onClick: () => setActionStatus(null),
              children: 'Dismiss',
            }),
          ],
        }),

      outlineOpen &&
        jsxs('div', {
          style: STYLES.drawer,
          'data-testid': 'imark-outline-drawer',
          children: [
            jsx('strong', { children: 'Outline' }),
            tocItems.length === 0
              ? jsx('span', { style: { color: 'var(--ui-text-tertiary)' }, children: 'No headings.' })
              : tocItems.map((item, idx) =>
                  jsx(
                    'button',
                    {
                      type: 'button',
                      onClick: () => sendToGuest({ type: 'scrollToAnchor', anchor: item.id }),
                      style: {
                        textAlign: 'left',
                        padding: '3px 6px',
                        paddingLeft: `${(item.level - 1) * 12 + 6}px`,
                        background: 'transparent',
                        border: 'none',
                        color: 'var(--ui-text)',
                        cursor: 'pointer',
                      },
                      children: item.title,
                    },
                    `${item.id}-${idx}`,
                  ),
                ),
          ],
        }),

      notesOpen &&
        jsxs('div', {
          style: STYLES.drawer,
          'data-testid': 'imark-notes-drawer',
          children: [
            jsx('strong', { children: 'Notes' }),
            notes.length === 0
              ? jsx('span', { style: { color: 'var(--ui-text-tertiary)' }, children: 'No notes in document.' })
              : notes.map((note, idx) =>
                  jsxs(
                    'div',
                    {
                      style: STYLES.noteCard,
                      children: [
                        jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '6px' },
                          children: [
                            jsxs('span', {
                              style: { color: 'var(--ui-text-secondary)', fontSize: '0.75rem' },
                              children: [
                                `Line ${note.line}`,
                                note.by ? ` · ${note.by}` : '',
                                note.color ? ` · ${note.color}` : '',
                                note.orphan ? ' · orphan' : '',
                                note.resolved ? ` · resolved ${note.resolved}` : '',
                              ],
                            }),
                            jsxs('div', {
                              style: { display: 'flex', gap: '4px' },
                              children: [
                                jsx(Button, {
                                  variant: 'ghost',
                                  size: 'sm',
                                  onClick: () =>
                                    sendToGuest({
                                      type: 'scrollToLine',
                                      line: Math.max(0, (note.line || 1) - 1),
                                    }),
                                  children: 'Jump',
                                }),
                                !note.resolved &&
                                  jsx(Button, {
                                    variant: 'secondary',
                                    size: 'sm',
                                    onClick: () => handleResolveNote(note.line),
                                    children: 'Resolve',
                                  }),
                              ],
                            }),
                          ],
                        }),
                        note.quote &&
                          jsx('div', {
                            style: { color: 'var(--ui-text-tertiary)', fontStyle: 'italic' },
                            children: `"${note.quote}"`,
                          }),
                        jsx('div', { children: note.body }),
                      ],
                    },
                    `${note.line}-${idx}`,
                  ),
                ),
          ],
        }),
        ],
      }),

      jsxs('div', {
        style: STYLES.body,
        children: [
          jsx('div', {
            style: {
              flex: 1,
              minHeight: 0,
              display: shellError || docError || !activePath || mode === 'edit' ? 'flex' : 'none',
              flexDirection: 'column',
            },
            children: shellError
                ? jsx(ErrorState, {
                    title: 'Imark Renderer Unavailable',
                    message: shellError.message,
                  })
                : docError
                  ? jsx(ErrorState, {
                      title: docError.code === 'safety_denied' ? 'Access Blocked' : 'Document Error',
                      message: docError.message,
                    })
                  : !activePath
                    ? jsx(EmptyState, {
                        title: 'No Markdown file open',
                        description: 'Enter a Markdown file path above to read and annotate it.',
                      })
                    : jsxs('div', {
                        style: STYLES.editorWrap,
                        'data-testid': 'imark-source-editor',
                        children: [
                          jsx(Textarea, {
                            value: draftSource,
                            onChange: (e) => {
                              setDraftSource(e.target.value)
                              setSourceDirty(e.target.value !== docContent)
                            },
                            'aria-label': 'Markdown source editor',
                            style: STYLES.textarea,
                          }),
                          jsxs('div', {
                            style: { display: 'flex', gap: '6px', justifyContent: 'flex-end' },
                            children: [
                              jsx(Button, {
                                variant: 'ghost',
                                size: 'sm',
                                disabled: !sourceDirty,
                                onClick: () => {
                                  setDraftSource(docContent)
                                  setSourceDirty(false)
                                },
                                children: 'Discard',
                              }),
                              jsx(Button, {
                                variant: 'primary',
                                size: 'sm',
                                disabled: !sourceDirty,
                                onClick: handleSaveSource,
                                children: 'Save',
                              }),
                            ],
                          }),
                        ],
                      }),
            }),
          !shellError &&
            bootstrapUrl &&
            jsxs(
              'div',
              {
                style: {
                  flex: 1,
                  minHeight: 0,
                  display: !docError && activePath && mode === 'view' ? 'flex' : 'none',
                  flexDirection: 'column',
                  position: 'relative',
                },
                children: [
                  jsx(
                    'div',
                    {
                      style: {
                        ...STYLES.banner,
                        display: bootstrapState.phase === 'loading' ? 'flex' : 'none',
                      },
                      'data-testid': 'imark-bootstrap-loading',
                      children: bootstrapState.message || 'Loading sandboxed reader…',
                    },
                    'imark-bootstrap-loading',
                  ),
                  jsx(
                    SandboxedFrame,
                    {
                      ref: frameRef,
                      src: bootstrapUrl,
                      title: frameTitle,
                      sandbox: 'allow-scripts',
                      style: STYLES.frame,
                    },
                    `imark-sandboxed-frame-${bootGen}`,
                  ),
                ],
              },
              'imark-frame-wrap',
            ),
        ],
      }),
    ],
  })
}

const imarkPlugin = {
  id: PLUGIN_ID,
  name: 'Imark',
  register(ctx) {
    profileDocCache.clear()
    const runtime = createImarkRuntime(ctx)

    ctx.register({
      id: PANE_ID,
      area: PANES_AREA,
      title: 'Imark',
      data: { placement: 'right', width: '540px' },
      render: () => jsx(ImarkPane, { ctx, runtime }),
    })

    ctx.register({
      id: 'imark-directive',
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'imark',
        render: ({ attrs, sessionId, streaming }) =>
          jsx(ImarkDirectiveCard, { attrs, sessionId, streaming, ctx, runtime }),
      },
    })

    ctx.register({
      id: 'statusbar',
      area: STATUSBAR_AREAS.right,
      order: 120,
      render: () => jsx(ImarkStatusIndicator, { runtime }),
    })

    ctx.register({
      id: 'palette-open-reader',
      area: PALETTE_AREA,
      data: {
        id: 'imark.openReader',
        label: 'Imark: Open Reader Pane',
        keywords: ['imark', 'markdown', 'reader', 'review'],
        run: () => {
          try {
            host?.revealPane?.(`${PLUGIN_ID}:${PANE_ID}`)
          } catch {
            // Non-fatal
          }
        },
      },
    })

    ctx.register({
      id: 'palette-open-app',
      area: PALETTE_AREA,
      data: {
        id: 'imark.openInApp',
        label: 'Imark: Open Active Document in Imark.app',
        keywords: ['imark', 'app', 'macos', 'open'],
        run: () => void runtime.openActiveInApp(),
      },
    })

    ctx.register({
      id: 'palette-approve-review',
      area: PALETTE_AREA,
      data: {
        id: 'imark.approveReview',
        label: 'Imark: Approve Active Review',
        keywords: ['imark', 'approve', 'review'],
        run: () => void runtime.decideActiveReview('approve'),
      },
    })

    ctx.register({
      id: 'palette-send-back-review',
      area: PALETTE_AREA,
      data: {
        id: 'imark.sendBackReview',
        label: 'Imark: Send Back Active Review',
        keywords: ['imark', 'send back', 'revise', 'review'],
        run: () => void runtime.decideActiveReview('request-changes'),
      },
    })

    ctx.onDispose(() => {
      runtime.dispose()
      profileDocCache.clear()
    })
  },
}

export default imarkPlugin
