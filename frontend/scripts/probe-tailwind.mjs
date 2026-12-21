import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_ROOT = path.resolve(__dirname, '..')
const GLOBALS_CSS = path.join(FRONTEND_ROOT, 'app', 'globals.css')
const UTILS_TS = path.join(FRONTEND_ROOT, 'lib', 'utils.ts')

const REQUIRED_TOKENS = [
  '--color-bg',
  '--color-surface',
  '--color-text-primary',
  '--color-brand-text',
  '--color-danger-text',
  '--color-primary',
]
const RADIUS_ORDER = ['--radius-sm', '--radius-md', '--radius-lg', '--radius-xl', '--radius-2xl']

function parsePx(raw) {
  const m = /^([0-9.]+)(px|rem)$/.exec(raw.trim())
  if (!m) return null
  return m[2] === 'rem' ? Number(m[1]) * 16 : Number(m[1])
}

function main() {
  const errors = []
  const css = readFileSync(GLOBALS_CSS, 'utf8')
  const utils = readFileSync(UTILS_TS, 'utf8')

  if (!/@import\s+["']tailwindcss["']\s*;/.test(css)) {
    errors.push('globals.css missing @import "tailwindcss";')
  }
  if (!/@theme\s*\{/.test(css)) {
    errors.push('globals.css missing @theme block')
  }
  if (!/(?:^|\n)\s*\.dark\s*\{/.test(css)) {
    errors.push('globals.css missing .dark override block')
  }
  for (const token of REQUIRED_TOKENS) {
    if (!new RegExp(`${token}\\s*:`).test(css)) {
      errors.push(`globals.css missing required token ${token}`)
    }
  }

  const radii = {}
  for (const token of RADIUS_ORDER) {
    const match = new RegExp(`${token}\\s*:\\s*([^;]+);`).exec(css)
    const px = match ? parsePx(match[1]) : null
    if (px === null) {
      errors.push(`globals.css missing or invalid radius token ${token}`)
    } else {
      radii[token] = px
    }
  }
  for (let i = 1; i < RADIUS_ORDER.length; i += 1) {
    const prev = RADIUS_ORDER[i - 1]
    const curr = RADIUS_ORDER[i]
    if (radii[prev] !== undefined && radii[curr] !== undefined && !(radii[prev] < radii[curr])) {
      errors.push(`Non-monotonic radius scale: ${prev} (${radii[prev]}px) >= ${curr} (${radii[curr]}px)`)
    }
  }

  // Anti-weakness guard: cn() must keep tailwind-merge so conflicting classes resolve deterministically.
  const utilsCode = utils.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:])\/\/.*$/gm, '$1')
  if (!/\bclsx\b/.test(utilsCode) || !/\btwMerge\b/.test(utilsCode)) {
    errors.push('lib/utils.ts must import and use both clsx and twMerge')
  }

  if (errors.length > 0) {
    for (const err of errors) {
      console.error(`[FAIL] probe-tailwind: ${err}`)
    }
    process.exit(1)
  }
  console.log('[PASS] probe-tailwind: Tailwind v4 tokens, monotonic radii, and cn() verified')
}

main()
