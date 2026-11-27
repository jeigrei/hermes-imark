import assert from 'node:assert/strict'
import test from 'node:test'

import {
  BOOTSTRAP_PROTOCOL,
  MAX_BOOTSTRAP_URL_CHARS,
  createBootstrapController,
  toBootstrapDataUrl,
  validateBootstrapBundle,
} from '../desktop/bootstrap_client.mjs'

function makeSampleBundle() {
  return {
    ok: true,
    protocol: BOOTSTRAP_PROTOCOL,
    bootstrapHtml: '<!doctype html><html><body>ok</body></html>',
    parts: [
      { id: 'bundle.css', kind: 'css', sha256: 'a'.repeat(64), byteLength: 5, data: 'body{}' },
      { id: 'mermaid.js', kind: 'js', sha256: 'b'.repeat(64), byteLength: 4, data: '1+1;' },
      { id: 'bundle.js', kind: 'js', sha256: 'c'.repeat(64), byteLength: 4, data: '2+2;' },
    ],
  }
}

test('toBootstrapDataUrl encodes UTF-8 and enforces <1 MiB limit', () => {
  const url = toBootstrapDataUrl('<!doctype html><p>héllo ✓</p>')
  assert.ok(url.startsWith('data:text/html;base64,'))
  assert.ok(url.length < MAX_BOOTSTRAP_URL_CHARS)
  const decoded = Buffer.from(url.slice('data:text/html;base64,'.length), 'base64').toString('utf8')
  assert.equal(decoded, '<!doctype html><p>héllo ✓</p>')

  assert.throws(() => toBootstrapDataUrl('a'.repeat(900 * 1024)), /exceeds 1 MiB/)
})

test('createBootstrapController drives handshake, authenticates event.source, supports reload, and cleans up', () => {
  const sent = []
  const states = []
  const frameWin = { id: 'guest-win' }
  const rogueWin = { id: 'rogue-win' }
  const ctrl = createBootstrapController({
    getFrameWindow: () => frameWin,
    postToFrame: (msg) => sent.push(msg),
    onStateChange: (s) => states.push(s),
    timeoutMs: 5000,
  })

  const bundle = makeSampleBundle()
  assert.equal(validateBootstrapBundle(bundle).ok, true)
  assert.equal(ctrl.start(bundle), true)
  assert.equal(states.at(-1).phase, 'loading')

  // Rogue sibling messages (bootstrapReady, ready, bootstrapError) are ignored without state change
  assert.equal(
    ctrl.handleMessage({ source: rogueWin, data: { type: 'bootstrapReady', protocol: BOOTSTRAP_PROTOCOL, bootNonce: 'ff'.repeat(16) } }),
    false,
  )
  assert.equal(ctrl.handleMessage({ source: rogueWin, data: { type: 'ready' } }), false)
  assert.equal(
    ctrl.handleMessage({
      source: rogueWin,
      data: { type: 'bootstrapError', protocol: BOOTSTRAP_PROTOCOL, code: 'hash_mismatch', message: 'spoofed' },
    }),
    false,
  )
  assert.equal(sent.length, 0)
  assert.equal(ctrl.getState().phase, 'loading')

  // Webapp intermediary message from authenticated frame window is ignored/consumed cleanly
  assert.equal(ctrl.handleMessage({ source: frameWin, data: { type: 'hermes-guest-loaded' } }), true)
  assert.equal(sent.length, 0)

  const nonce = '0123456789abcdef0123456789abcdef'
  assert.equal(
    ctrl.handleMessage({ source: frameWin, data: { type: 'bootstrapReady', protocol: BOOTSTRAP_PROTOCOL, bootNonce: nonce } }),
    true,
  )
  assert.equal(sent.length, 4)
  assert.equal(sent[0].type, 'bootstrapInit')
  assert.equal(sent[0].bootNonce, nonce)
  assert.equal(sent[0].totalParts, 3)
  const firstSessionId = sent[0].sessionId
  assert.deepEqual(
    sent.slice(1).map((m) => [m.type, m.index, m.id]),
    [
      ['bootstrapPart', 0, 'bundle.css'],
      ['bootstrapPart', 1, 'mermaid.js'],
      ['bootstrapPart', 2, 'bundle.js'],
    ],
  )

  // Duplicate bootstrapReady with same nonce does not resend
  assert.equal(
    ctrl.handleMessage({ source: frameWin, data: { type: 'bootstrapReady', protocol: BOOTSTRAP_PROTOCOL, bootNonce: nonce } }),
    true,
  )
  assert.equal(sent.length, 4)

  // Ready transitions state and leaves non-bootstrap handler able to see 'ready'
  assert.equal(ctrl.handleMessage({ source: frameWin, data: { type: 'ready' } }), false)
  assert.equal(ctrl.getState().phase, 'ready')

  // Guest reload: fresh bootstrapReady with a different nonce restarts the session
  const nonce2 = 'fedcba9876543210fedcba9876543210'
  assert.equal(
    ctrl.handleMessage({ source: frameWin, data: { type: 'bootstrapReady', protocol: BOOTSTRAP_PROTOCOL, bootNonce: nonce2 } }),
    true,
  )
  assert.equal(ctrl.getState().phase, 'loading')
  assert.equal(sent.length, 8)
  assert.equal(sent[4].type, 'bootstrapInit')
  assert.equal(sent[4].bootNonce, nonce2)
  assert.notEqual(sent[4].sessionId, firstSessionId)
  assert.equal(ctrl.handleMessage({ source: frameWin, data: { type: 'ready' } }), false)
  assert.equal(ctrl.getState().phase, 'ready')

  ctrl.dispose()
})

test('createBootstrapController surfaces bootstrapError and timeout failures', async () => {
  const states = []
  const frameWin = { id: 'guest-win' }
  const ctrl = createBootstrapController({
    getFrameWindow: () => frameWin,
    postToFrame: () => {},
    onStateChange: (s) => states.push(s),
    timeoutMs: 40,
  })

  assert.equal(ctrl.start(makeSampleBundle()), true)
  await new Promise((r) => setTimeout(r, 80))
  assert.equal(ctrl.getState().phase, 'failed')
  assert.equal(ctrl.getState().code, 'host_timeout')

  assert.equal(ctrl.start(makeSampleBundle()), true)
  assert.equal(
    ctrl.handleMessage({
      source: frameWin,
      data: {
        type: 'bootstrapError',
        protocol: BOOTSTRAP_PROTOCOL,
        code: 'hash_mismatch',
        message: 'SHA-256 verification failed',
      },
    }),
    true,
  )
  assert.equal(ctrl.getState().phase, 'failed')
  assert.equal(ctrl.getState().code, 'hash_mismatch')
  ctrl.dispose()
})

test('createBootstrapController fails closed when neither frame nor getFrameWindow is supplied', () => {
  assert.throws(() => createBootstrapController(), /requires frame or getFrameWindow/)
  assert.throws(() => createBootstrapController({}), /requires frame or getFrameWindow/)
  assert.throws(() => createBootstrapController({ postToFrame: () => {} }), /requires frame or getFrameWindow/)
})
