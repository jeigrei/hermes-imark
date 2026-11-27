import * as esbuild from 'esbuild'
import { createHash } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const OUT = 'dist'
mkdirSync(OUT, { recursive: true })

const sharedMermaid = {
  name: 'shared-mermaid',
  setup(build) {
    build.onResolve({ filter: /^mermaid$/ }, () => ({ path: 'mermaid', namespace: 'shared-mermaid' }))
    build.onLoad({ filter: /.*/, namespace: 'shared-mermaid' }, () => ({
      contents: 'const mermaid = window.imarkMermaid\nexport default mermaid\n',
      loader: 'js',
    }))
  },
}

const pageKatex = {
  name: 'page-katex',
  setup(build) {
    build.onResolve({ filter: /^katex$/ }, () => ({ path: 'katex', namespace: 'page-katex' }))
    build.onLoad({ filter: /.*/, namespace: 'page-katex' }, () => ({
      contents: 'const katex = globalThis.imarkKatex\nexport default katex\n',
      loader: 'js',
    }))
  },
}

const mermaid = await esbuild.build({
  entryPoints: { mermaid: 'src/mermaid-global.js' },
  plugins: [pageKatex],
  bundle: true,
  minify: false,
  format: 'iife',
  target: ['safari17', 'chrome120'],
  outdir: OUT,
  legalComments: 'inline',
  logLevel: 'warning',
  metafile: true,
})

const result = await esbuild.build({
  entryPoints: ['src/main.js'],
  bundle: true,
  minify: false,
  format: 'iife',
  target: ['safari17', 'chrome120'],
  outfile: `${OUT}/bundle.js`,
  plugins: [sharedMermaid],
  loader: {
    '.woff2': 'dataurl',
    '.woff': 'dataurl',
    '.ttf': 'dataurl',
  },
  legalComments: 'inline',
  logLevel: 'warning',
  metafile: true,
})

// Keep only woff2 font data URLs in bundle.css (all modern browsers/Chromium/WebKit support woff2),
// keeping the readable CSS bundle compact and well under the 64 MB repo budget.
const bundleCssPath = `${OUT}/bundle.css`
const rawCss = readFileSync(bundleCssPath, 'utf8')
const compactCss = rawCss.replace(
  /,\s*url\(data:font\/(?:woff|ttf);base64,[A-Za-z0-9+/=]*\)\s*format\("(?:woff|truetype)"\)/g,
  '',
)
writeFileSync(bundleCssPath, compactCss, 'utf8')

const mermaidJs = readFileSync(`${OUT}/mermaid.js`, 'utf8')
const bundleJs = readFileSync(`${OUT}/bundle.js`, 'utf8')

// Escape script-closing tags, script-opening tags, and HTML comment openers before inline
// embedding so no HTML script/style interpolation or parser-state injection can occur.
const escapeInlineScript = (code) =>
  code
    .replace(/<!--/g, '\\x3c!--')
    .replace(/<\/script/gi, '\\x3c/script')
    .replace(/<script/gi, '\\x3cscript')
const escapeInlineStyle = (css) => css.replace(/<\/style/gi, '\\3c /style')

const mermaidInline = `\n${escapeInlineScript(mermaidJs)}\n    `
const bundleInline = `\n${escapeInlineScript(bundleJs)}\n    `
const sha256Base64 = (text) => createHash('sha256').update(text, 'utf8').digest('base64')
const scriptHashes = [
  `'sha256-${sha256Base64(mermaidInline)}'`,
  `'sha256-${sha256Base64(bundleInline)}'`,
]

const CSP = [
  "default-src 'none'",
  'img-src data:',
  "style-src 'unsafe-inline'",
  'font-src data:',
  `script-src ${scriptHashes.join(' ')}`,
  "connect-src 'none'",
  "frame-src 'none'",
  "object-src 'none'",
  "form-action 'none'",
  "base-uri 'none'",
].join('; ') + ';'

const mitNotice = existsSync('LICENSE')
  ? readFileSync('LICENSE', 'utf8').trim().replace(/-->/g, '-- >')
  : 'MIT License'

const shellHtml = `<!doctype html>
<!--
${mitNotice}

Third-party dependency licences are listed in THIRD-PARTY.md (dist/THIRD-PARTY.md).
-->
<html lang="en" data-width="normal">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta http-equiv="Content-Security-Policy" content="${CSP}" />
    <title>Imark</title>
    <style>
${escapeInlineStyle(compactCss)}
    </style>
  </head>
  <body>
    <main id="content"></main>
    <script>${mermaidInline}</script>
    <script>${bundleInline}</script>
  </body>
</html>
`
writeFileSync(`${OUT}/shell.html`, shellHtml, 'utf8')

const sha256Hex = (text) => createHash('sha256').update(text, 'utf8').digest('hex')
const expectedParts = [
  {
    id: 'bundle.css',
    kind: 'css',
    mime: 'text/css',
    sha256: sha256Hex(compactCss),
    byteLength: Buffer.byteLength(compactCss, 'utf8'),
  },
  {
    id: 'mermaid.js',
    kind: 'js',
    mime: 'text/javascript',
    sha256: sha256Hex(mermaidJs),
    byteLength: Buffer.byteLength(mermaidJs, 'utf8'),
  },
  {
    id: 'bundle.js',
    kind: 'js',
    mime: 'text/javascript',
    sha256: sha256Hex(bundleJs),
    byteLength: Buffer.byteLength(bundleJs, 'utf8'),
  },
]

const bootstrapTemplate = readFileSync('src/bootstrap.js', 'utf8')
const bootstrapScript = `\n${escapeInlineScript(
  bootstrapTemplate.replace('__EXPECTED_PARTS_JSON__', `Object.freeze(${JSON.stringify(expectedParts)}.map((p) => Object.freeze(p)))`),
)}\n    `
const bootstrapScriptHash = `'sha256-${sha256Base64(bootstrapScript)}'`
const BOOTSTRAP_CSP = [
  "default-src 'none'",
  'img-src data:',
  "style-src 'unsafe-inline'",
  'font-src data:',
  `script-src ${bootstrapScriptHash} blob:`,
  "connect-src 'none'",
  "frame-src 'none'",
  "object-src 'none'",
  "form-action 'none'",
  "base-uri 'none'",
].join('; ') + ';'

const bootstrapHtml = `<!doctype html>
<!--
${mitNotice}

Third-party dependency licences are listed in THIRD-PARTY.md (dist/THIRD-PARTY.md).
-->
<html lang="en" data-width="normal">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta http-equiv="Content-Security-Policy" content="${BOOTSTRAP_CSP}" />
    <title>Imark</title>
    <style>
      #imark-bootstrap-status {
        position: fixed;
        inset: 0;
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        gap: 6px;
        padding: 24px;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        font-size: 13px;
        line-height: 1.4;
        color: #1f2328;
        background: #ffffff;
        text-align: center;
        z-index: 9999;
      }
      #imark-bootstrap-status[data-state="error"] {
        color: #cf222e;
        background: #fff8f8;
      }
      #imark-bootstrap-title {
        font-weight: 600;
      }
      #imark-bootstrap-detail {
        opacity: 0.8;
        max-width: 420px;
        word-break: break-word;
      }
      @media (prefers-color-scheme: dark) {
        #imark-bootstrap-status {
          color: #e6edf3;
          background: #0d1117;
        }
        #imark-bootstrap-status[data-state="error"] {
          color: #ff7b72;
          background: #1c1214;
        }
      }
    </style>
  </head>
  <body>
    <div id="imark-bootstrap-status" data-state="loading" role="status" aria-live="polite">
      <div id="imark-bootstrap-title">Loading Imark renderer…</div>
      <div id="imark-bootstrap-detail">Initializing sandboxed bootstrap</div>
    </div>
    <main id="content"></main>
    <script>${bootstrapScript}</script>
  </body>
</html>
`
writeFileSync(`${OUT}/bootstrap.html`, bootstrapHtml, 'utf8')

// Generate third-party license notices from the exact esbuild metafiles.
const meta = {
  inputs: { ...mermaid.metafile.inputs, ...result.metafile.inputs },
  outputs: { ...mermaid.metafile.outputs, ...result.metafile.outputs },
}

function bundledPackageDirs(inputs) {
  const dirs = new Set()
  for (const input of Object.keys(inputs)) {
    const at = input.lastIndexOf('node_modules/')
    if (at < 0) continue
    const prefix = input.slice(0, at + 'node_modules/'.length)
    const rest = input.slice(at + 'node_modules/'.length).split('/')
    const pkgName = rest[0].startsWith('@') ? `${rest[0]}/${rest[1]}` : rest[0]
    dirs.add(`${prefix}${pkgName}`)
  }
  return [...dirs].sort()
}

const LICENCE_NAME_RE = /^(?:LICENSE|LICENCE|COPYING|UNLICENSE)(?:[.-].*)?$/i
function readLicenceText(dir) {
  const entries = readdirSync(dir)
    .filter((name) => LICENCE_NAME_RE.test(name))
    .sort((a, b) => a.length - b.length || a.localeCompare(b))
  for (const name of entries) {
    const full = join(dir, name)
    if (!statSync(full).isFile()) continue
    const text = readFileSync(full, 'utf8').trim().replace(/[ \t]+$/gm, '')
    if (text) return text
  }
  return ''
}

function fenced(text) {
  const longest = Math.max(2, ...[...text.matchAll(/`+/g)].map((m) => m[0].length))
  const fence = '`'.repeat(longest + 1)
  return `${fence}\n${text}\n${fence}`
}

const found = new Map()
for (const dir of bundledPackageDirs(meta.inputs)) {
  const manifest = join(dir, 'package.json')
  if (!existsSync(manifest)) continue
  const pkg = JSON.parse(readFileSync(manifest, 'utf8'))
  if (!pkg.name) continue
  const key = `${pkg.name}@${pkg.version ?? ''}`
  if (found.has(key)) continue
  const licence = typeof pkg.license === 'string' ? pkg.license : pkg.license?.type ?? 'see text'
  const url = pkg.homepage ?? pkg.repository?.url?.replace(/^git\+|\.git$/g, '') ?? ''
  found.set(key, {
    name: pkg.name,
    version: pkg.version ?? '',
    licence,
    url,
    text: readLicenceText(dir),
  })
}

const list = [...found.values()].sort(
  (a, b) => a.name.localeCompare(b.name) || a.version.localeCompare(b.version),
)
const thirdPartyMd = `# Third-party licences

This bundle includes the permissive third-party packages below (upstream Imark
MIT License + bundled dependencies). Generated by \`renderer/build.mjs\`.

${list.length} packages: ${[...new Set(list.map((p) => p.licence))].sort().join(', ')}.

${list
  .map(
    (p) => `## ${p.name} ${p.version}

${p.licence}${p.url ? ` · ${p.url}` : ''}

${p.text ? fenced(p.text) : '_No licence text shipped with the package._'}`,
  )
  .join('\n\n')}
`

writeFileSync('THIRD-PARTY.md', thirdPartyMd, 'utf8')
writeFileSync(`${OUT}/THIRD-PARTY.md`, thirdPartyMd, 'utf8')
if (existsSync('../plugin.yaml')) {
  const bodyWithoutHeading = thirdPartyMd.replace(/^# Third-party licences\n+/, '')
  const rootThirdPartyMd = `# Third-Party Notices

This plugin (\`hermes-imark\`) bundles the sandboxed Imark renderer derived from upstream **Imark** plus all ${list.length} permissive third-party npm packages included in \`renderer/dist/\`.

## Upstream Imark

MIT · https://github.com/migsilva89/imark

${fenced(mitNotice)}

${bodyWithoutHeading}`
  writeFileSync('../THIRD-PARTY.md', rootThirdPartyMd, 'utf8')
}
if (existsSync('LICENSE')) {
  copyFileSync('LICENSE', `${OUT}/LICENSE`)
}

console.log(`renderer → ${OUT}/{shell.html,bootstrap.html,mermaid.js,bundle.js,bundle.css,THIRD-PARTY.md,LICENSE} (${list.length} packages)`)
