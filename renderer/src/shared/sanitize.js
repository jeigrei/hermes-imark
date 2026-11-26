const ALLOWED_TAGS = new Set([
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'p', 'br', 'hr', 'blockquote', 'pre', 'code',
  'em', 'strong', 'i', 'b', 'u', 's', 'del', 'ins', 'mark', 'small', 'sub', 'sup', 'kbd', 'abbr', 'cite', 'q', 'var', 'samp',
  'ul', 'ol', 'li', 'dl', 'dt', 'dd',
  'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption', 'colgroup', 'col',
  'a', 'img', 'div', 'span', 'header', 'section', 'aside', 'details', 'summary', 'figure', 'figcaption',
  'input',
  // KaTeX MathML elements
  'math', 'semantics', 'mrow', 'mi', 'mo', 'mn', 'msup', 'msub', 'msubsup',
  'mfrac', 'msqrt', 'mroot', 'mtext', 'mspace', 'mtable', 'mtr', 'mtd',
  'mover', 'munder', 'munderover', 'menclose', 'mstyle', 'mpadded', 'mphantom',
  'annotation',
])

const MATHML_NS = 'http://www.w3.org/1998/Math/MathML'
const MATHML_ATTRS = new Set([
  'display', 'accent', 'stretchy', 'notation', 'minsize', 'width', 'height',
  'lspace', 'voffset', 'scriptlevel', 'displaystyle', 'mathvariant',
  'mathcolor', 'mathbackground', 'fence', 'rowspacing', 'columnalign',
  'columnspacing',
])

const DROP_WITH_CONTENT = new Set([
  'script', 'style', 'iframe', 'object', 'embed', 'applet', 'frame', 'frameset',
  'noscript', 'template', 'foreignobject', 'form', 'base', 'meta', 'link', 'textarea', 'select', 'option',
])

const KATEX_SVG_TAGS = new Set(['svg', 'path', 'line'])
const KATEX_SVG_ATTRS = new Set([
  'xmlns', 'width', 'height', 'viewbox', 'preserveaspectratio',
  'd', 'x1', 'y1', 'x2', 'y2', 'stroke-width', 'aria-hidden', 'focusable',
])

const ALLOWED_ATTRS = new Set([
  'id', 'class', 'title', 'alt', 'href', 'src', 'rel',
  'type', 'checked', 'disabled', 'open', 'colspan', 'rowspan', 'align', 'start',
  'data-line', 'data-task', 'data-graph', 'data-lang', 'data-wikilink', 'data-blocked-image',
  'aria-hidden', 'aria-label', 'role', 'encoding', 'xmlns',
])

const SAFE_LOCAL_IMAGE_RE = /^data:image\/(?:png|jpeg|gif|webp|avif);base64,[A-Za-z0-9+/=]+$/i
const SAFE_EXTERNAL_URL_RE = /^(?:https?|mailto):/i
const CONTROL_AND_WS_RE = /[\u0000-\u0020\u007f]+/g

export function isSafeLocalImageDataUrl(url) {
  return typeof url === 'string' && SAFE_LOCAL_IMAGE_RE.test(url.trim())
}

export function isSafeHref(href) {
  if (typeof href !== 'string') return false
  const cleaned = href.replace(CONTROL_AND_WS_RE, '')
  if (!cleaned) return false
  if (cleaned.startsWith('#')) return true
  if (cleaned.startsWith('imark://file')) return true
  if (SAFE_EXTERNAL_URL_RE.test(cleaned)) return true
  return false
}

const SAFE_STYLE_PROPS = new Set([
  'height', 'width', 'min-width', 'max-width', 'min-height', 'max-height',
  'top', 'bottom', 'left', 'right',
  'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
  'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
  'vertical-align', 'font-size', 'font-weight', 'font-style',
  'color', 'background-color', 'border', 'border-color', 'border-width', 'border-style',
  'border-top', 'border-right', 'border-bottom', 'border-left',
  'border-top-width', 'border-right-width', 'border-bottom-width', 'border-left-width',
  'position', 'display', 'transform', 'line-height', 'text-align',
])

function sanitizeStyleValue(raw) {
  if (typeof raw !== 'string') return ''
  const out = []
  for (const decl of raw.split(';')) {
    const colon = decl.indexOf(':')
    if (colon < 0) continue
    const prop = decl.slice(0, colon).trim().toLowerCase()
    const val = decl.slice(colon + 1).trim()
    if (!SAFE_STYLE_PROPS.has(prop)) continue
    if (!val || /url\s*\(|expression\s*\(|@import|javascript:|vbscript:|behavior\s*:|\\|\/\*/i.test(val)) {
      continue
    }
    out.push(`${prop}: ${val}`)
  }
  return out.join('; ')
}

export function sanitizeHtml(html, { resolveLocalImage = () => null, taskKey = '' } = {}) {
  if (typeof html !== 'string' || !html) return ''
  const doc = new DOMParser().parseFromString(html, 'text/html')

  function cleanNode(node, inKatex = false) {
    for (const child of [...node.childNodes]) {
      if (child.nodeType === Node.COMMENT_NODE) {
        child.remove()
        continue
      }
      if (child.nodeType !== Node.ELEMENT_NODE) continue

      const tag = child.tagName.toLowerCase()
      if (DROP_WITH_CONTENT.has(tag)) {
        child.remove()
        continue
      }

      if (KATEX_SVG_TAGS.has(tag)) {
        if (!inKatex) {
          child.remove()
          continue
        }
        for (const attr of [...child.attributes]) {
          const name = attr.name.toLowerCase()
          if (!KATEX_SVG_ATTRS.has(name)) {
            child.removeAttribute(attr.name)
          }
        }
        cleanNode(child, true)
        continue
      }

      if (!ALLOWED_TAGS.has(tag)) {
        // Unwrap unknown benign tags into their children
        cleanNode(child, inKatex)
        child.replaceWith(...child.childNodes)
        continue
      }

      if (tag === 'input') {
        const type = (child.getAttribute('type') || '').toLowerCase()
        const isTask = child.classList.contains('task-list-item-checkbox')
        const taskVal = child.getAttribute('data-task') || ''
        const validKey = taskKey && taskVal.startsWith(`${taskKey}:`)
        if (type !== 'checkbox' || !isTask || !validKey) {
          child.remove()
          continue
        }
      }

      for (const attr of [...child.attributes]) {
        const name = attr.name.toLowerCase()
        if (name.startsWith('on')) {
          child.removeAttribute(attr.name)
          continue
        }
        if (name === 'style') {
          const safeStyle = sanitizeStyleValue(attr.value)
          if (safeStyle) child.setAttribute('style', safeStyle)
          else child.removeAttribute('style')
          continue
        }
        if (name === 'href' && tag !== 'a') {
          child.removeAttribute(attr.name)
          continue
        }
        if (name === 'src' && tag !== 'img') {
          child.removeAttribute(attr.name)
          continue
        }
        const isMathML = child.namespaceURI === MATHML_NS
        if (!ALLOWED_ATTRS.has(name) && !(isMathML && MATHML_ATTRS.has(name))) {
          child.removeAttribute(attr.name)
          continue
        }
        if (name === 'xmlns' && tag !== 'math') {
          child.removeAttribute(attr.name)
        }
      }

      if (tag === 'img') {
        const rawSrc = child.getAttribute('src')
        const resolved = rawSrc ? resolveLocalImage(rawSrc) : null
        const candidate = resolved ?? rawSrc
        if (isSafeLocalImageDataUrl(candidate)) {
          child.setAttribute('src', candidate.trim())
          child.removeAttribute('data-blocked-image')
        } else {
          child.removeAttribute('src')
          child.setAttribute('data-blocked-image', 'true')
        }
      }

      if (tag === 'a') {
        const href = child.getAttribute('href')
        if (href !== null) {
          if (!isSafeHref(href)) {
            child.removeAttribute('href')
          } else if (/^https?:/i.test(href.replace(CONTROL_AND_WS_RE, ''))) {
            child.setAttribute('rel', 'noopener noreferrer')
          }
        }
      }

      const childInKatex = inKatex || child.classList.contains('katex')
      cleanNode(child, childInKatex)
    }
  }

  cleanNode(doc.body)
  return doc.body.innerHTML
}
