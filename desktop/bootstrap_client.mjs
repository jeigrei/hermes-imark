export const BOOTSTRAP_PROTOCOL = 'imark-bootstrap/v1'
export const MAX_BOOTSTRAP_URL_CHARS = 1024 * 1024
export const DEFAULT_BOOTSTRAP_TIMEOUT_MS = 15000

const NONCE_RE = /^[a-f0-9]{16,128}$/i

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
        // Ignore duplicate bootstrapReady for the same nonce/session.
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
