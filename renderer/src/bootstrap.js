(function () {
  'use strict'

  const PROTOCOL = 'imark-bootstrap/v1'
  const INIT_TIMEOUT_MS = 8000
  const PARTS_TIMEOUT_MS = 15000
  const SESSION_ID_RE = /^[A-Za-z0-9_-]{16,128}$/

  // Pinned at build time by renderer/build.mjs (exact order, id, kind, mime, sha256, byteLength).
  const EXPECTED_PARTS = __EXPECTED_PARTS_JSON__

  const statusEl = document.getElementById('imark-bootstrap-status')
  const titleEl = document.getElementById('imark-bootstrap-title')
  const detailEl = document.getElementById('imark-bootstrap-detail')

  let phase = 'init'
  let bootNonce = null
  let sessionId = null
  let expectedIndex = 0
  let initTimer = 0
  let partsTimer = 0
  const receivedParts = []

  function setStatus(state, title, detail) {
    if (!statusEl) return
    statusEl.dataset.state = state
    if (titleEl) titleEl.textContent = title
    if (detailEl) detailEl.textContent = detail
  }

  function clearTimers() {
    if (initTimer) {
      clearTimeout(initTimer)
      initTimer = 0
    }
    if (partsTimer) {
      clearTimeout(partsTimer)
      partsTimer = 0
    }
  }

  function postToParent(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, '*')
    }
  }

  function fail(code, message) {
    if (phase === 'failed' || phase === 'loaded') return
    phase = 'failed'
    clearTimers()
    receivedParts.length = 0
    window.removeEventListener('message', onMessage)
    setStatus('error', 'Failed to load Imark renderer', `${message} (${code})`)
    postToParent({
      type: 'bootstrapError',
      protocol: PROTOCOL,
      code,
      message,
      bootNonce,
      sessionId,
    })
  }

  // Pure-JS FIPS 180-4 SHA-256 over Uint8Array (crypto.subtle is unavailable in opaque data: contexts).
  const SHA256_K = new Int32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ])
  const SHA256_W = new Int32Array(64)

  function sha256Hex(bytes) {
    const len = bytes.length
    const bitLenHi = Math.floor((len * 8) / 0x100000000)
    const bitLenLo = (len * 8) >>> 0
    const paddedLen = Math.ceil((len + 9) / 64) * 64
    const buf = new Uint8Array(paddedLen)
    buf.set(bytes)
    buf[len] = 0x80
    const view = new DataView(buf.buffer)
    view.setUint32(paddedLen - 8, bitLenHi, false)
    view.setUint32(paddedLen - 4, bitLenLo, false)

    let h0 = 0x6a09e667 | 0
    let h1 = 0xbb67ae85 | 0
    let h2 = 0x3c6ef372 | 0
    let h3 = 0xa54ff53a | 0
    let h4 = 0x510e527f | 0
    let h5 = 0x9b05688c | 0
    let h6 = 0x1f83d9ab | 0
    let h7 = 0x5be0cd19 | 0

    for (let offset = 0; offset < paddedLen; offset += 64) {
      for (let i = 0; i < 16; i++) {
        SHA256_W[i] = view.getInt32(offset + i * 4, false)
      }
      for (let i = 16; i < 64; i++) {
        const w15 = SHA256_W[i - 15]
        const w2 = SHA256_W[i - 2]
        const s0 = ((w15 >>> 7) | (w15 << 25)) ^ ((w15 >>> 18) | (w15 << 14)) ^ (w15 >>> 3)
        const s1 = ((w2 >>> 17) | (w2 << 15)) ^ ((w2 >>> 19) | (w2 << 13)) ^ (w2 >>> 10)
        SHA256_W[i] = (SHA256_W[i - 16] + s0 + SHA256_W[i - 7] + s1) | 0
      }

      let a = h0
      let b = h1
      let c = h2
      let d = h3
      let e = h4
      let f = h5
      let g = h6
      let h = h7

      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7))
        const ch = (e & f) ^ (~e & g)
        const temp1 = (h + S1 + ch + SHA256_K[i] + SHA256_W[i]) | 0
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10))
        const maj = (a & b) ^ (a & c) ^ (b & c)
        const temp2 = (S0 + maj) | 0

        h = g
        g = f
        f = e
        e = (d + temp1) | 0
        d = c
        c = b
        b = a
        a = (temp1 + temp2) | 0
      }

      h0 = (h0 + a) | 0
      h1 = (h1 + b) | 0
      h2 = (h2 + c) | 0
      h3 = (h3 + d) | 0
      h4 = (h4 + e) | 0
      h5 = (h5 + f) | 0
      h6 = (h6 + g) | 0
      h7 = (h7 + h) | 0
    }

    const words = [h0, h1, h2, h3, h4, h5, h6, h7]
    let hex = ''
    for (let i = 0; i < 8; i++) {
      hex += (words[i] >>> 0).toString(16).padStart(8, '0')
    }
    return hex
  }

  function hasLoneSurrogate(str) {
    for (let i = 0; i < str.length; i++) {
      const code = str.charCodeAt(i)
      if (code >= 0xd800 && code <= 0xdbff) {
        if (i + 1 >= str.length) return true
        const next = str.charCodeAt(i + 1)
        if (next < 0xdc00 || next > 0xdfff) return true
        i += 1
      } else if (code >= 0xdc00 && code <= 0xdfff) {
        return true
      }
    }
    return false
  }

  function loadVerifiedPart(part) {
    return new Promise((resolve, reject) => {
      if (part.spec.kind === 'css') {
        const style = document.createElement('style')
        style.dataset.partId = part.spec.id
        style.textContent = new TextDecoder().decode(part.bytes)
        document.head.appendChild(style)
        resolve()
        return
      }
      const blob = new Blob([part.bytes], { type: part.spec.mime })
      const url = URL.createObjectURL(blob)
      const script = document.createElement('script')
      script.src = url
      script.onload = () => {
        URL.revokeObjectURL(url)
        resolve()
      }
      script.onerror = () => {
        URL.revokeObjectURL(url)
        reject(new Error(`Failed to load script ${part.spec.id}`))
      }
      document.body.appendChild(script)
    })
  }

  async function verifyAndExecute() {
    setStatus('loading', 'Verifying Imark renderer…', 'Checking SHA-256 integrity of all parts')

    for (let i = 0; i < EXPECTED_PARTS.length; i++) {
      const entry = receivedParts[i]
      if (!entry || entry.bytes.length !== EXPECTED_PARTS[i].byteLength) {
        fail('length_mismatch', `Part ${EXPECTED_PARTS[i].id} length mismatch.`)
        return
      }
      const actualHash = sha256Hex(entry.bytes)
      if (actualHash !== EXPECTED_PARTS[i].sha256) {
        fail('hash_mismatch', `SHA-256 verification failed for ${EXPECTED_PARTS[i].id}.`)
        return
      }
    }

    // All parts verified before any blob URL is created or executed.
    phase = 'executing'
    window.removeEventListener('message', onMessage)
    setStatus('loading', 'Starting Imark renderer…', 'Applying verified stylesheet and scripts')

    const partsToRun = receivedParts.splice(0, receivedParts.length)
    try {
      for (const part of partsToRun) {
        await loadVerifiedPart(part)
      }
      phase = 'loaded'
      if (statusEl && statusEl.parentNode) {
        statusEl.parentNode.removeChild(statusEl)
      }
    } catch (err) {
      fail('execution_error', err instanceof Error ? err.message : 'Renderer execution failed.')
    }
  }

  function onMessage(event) {
    // Accept messages strictly from the immediate parent (host on native, intermediary on web).
    if (!window.parent || window.parent === window || event.source !== window.parent) {
      return
    }
    if (phase === 'loaded' || phase === 'failed') {
      return
    }

    const msg = event.data
    if (!msg || typeof msg !== 'object' || Array.isArray(msg)) {
      fail('invalid_message', 'Malformed bootstrap message.')
      return
    }
    if (typeof msg.type !== 'string' || msg.type.length === 0 || msg.type.length > 64) {
      fail('invalid_type', 'Missing or invalid message type.')
      return
    }
    if (msg.protocol !== PROTOCOL) {
      fail('unexpected_message', `Unexpected message '${msg.type}' during ${phase}.`)
      return
    }

    if (phase === 'awaiting_init') {
      if (msg.type !== 'bootstrapInit') {
        fail('unexpected_message', `Expected bootstrapInit, got '${msg.type}'.`)
        return
      }
      if (msg.bootNonce !== bootNonce) {
        fail('nonce_mismatch', 'Bootstrap nonce mismatch.')
        return
      }
      if (typeof msg.sessionId !== 'string' || !SESSION_ID_RE.test(msg.sessionId)) {
        fail('invalid_session', 'Invalid bootstrap sessionId.')
        return
      }
      if (msg.totalParts !== EXPECTED_PARTS.length) {
        fail('invalid_part_count', `Expected ${EXPECTED_PARTS.length} parts.`)
        return
      }

      clearTimers()
      sessionId = msg.sessionId
      phase = 'receiving_parts'
      expectedIndex = 0
      setStatus('loading', 'Loading Imark renderer…', `Receiving part 0/${EXPECTED_PARTS.length}`)
      partsTimer = setTimeout(
        () => fail('parts_timeout', 'Timed out waiting for all renderer parts.'),
        PARTS_TIMEOUT_MS,
      )
      return
    }

    if (phase === 'receiving_parts') {
      if (msg.type !== 'bootstrapPart') {
        fail('unexpected_message', `Expected bootstrapPart, got '${msg.type}'.`)
        return
      }
      if (msg.bootNonce !== bootNonce || msg.sessionId !== sessionId) {
        fail('session_mismatch', 'Bootstrap nonce or session mismatch.')
        return
      }
      if (!Number.isInteger(msg.index) || msg.index !== expectedIndex) {
        fail('out_of_order', `Expected part index ${expectedIndex}, got ${String(msg.index)}.`)
        return
      }

      const spec = EXPECTED_PARTS[expectedIndex]
      if (
        msg.id !== spec.id ||
        msg.kind !== spec.kind ||
        msg.sha256 !== spec.sha256 ||
        msg.byteLength !== spec.byteLength
      ) {
        fail('part_metadata_mismatch', `Metadata mismatch for part ${spec.id}.`)
        return
      }

      if (typeof msg.data !== 'string' || msg.data.length > spec.byteLength || hasLoneSurrogate(msg.data)) {
        fail('malformed_part_data', `Invalid payload data for part ${spec.id}.`)
        return
      }

      const bytes = new TextEncoder().encode(msg.data)
      if (bytes.length !== spec.byteLength) {
        fail('length_mismatch', `Byte length mismatch for part ${spec.id}.`)
        return
      }

      receivedParts.push({ spec, bytes })
      expectedIndex += 1
      setStatus('loading', 'Loading Imark renderer…', `Receiving part ${expectedIndex}/${EXPECTED_PARTS.length}`)

      if (expectedIndex === EXPECTED_PARTS.length) {
        clearTimers()
        phase = 'verifying'
        verifyAndExecute()
      }
      return
    }

    fail('unexpected_message', `Unexpected message '${msg.type}' during ${phase}.`)
  }

  function start() {
    if (!window.parent || window.parent === window) {
      fail('no_parent', 'Renderer must be hosted inside a sandboxed parent frame.')
      return
    }
    if (typeof crypto === 'undefined' || typeof crypto.getRandomValues !== 'function') {
      fail('no_rng', 'Cryptographic random generator unavailable.')
      return
    }

    const nonceBytes = new Uint8Array(16)
    crypto.getRandomValues(nonceBytes)
    bootNonce = Array.from(nonceBytes, (b) => b.toString(16).padStart(2, '0')).join('')

    phase = 'awaiting_init'
    setStatus('loading', 'Loading Imark renderer…', 'Waiting for authenticated host bundle')
    window.addEventListener('message', onMessage)
    initTimer = setTimeout(
      () => fail('init_timeout', 'Timed out waiting for host initialization.'),
      INIT_TIMEOUT_MS,
    )
    postToParent({
      type: 'bootstrapReady',
      protocol: PROTOCOL,
      bootNonce,
    })
  }

  start()
})()
