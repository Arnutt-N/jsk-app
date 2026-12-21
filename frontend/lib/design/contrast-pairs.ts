export interface RgbColor {
  r: number
  g: number
  b: number
}

export interface ContrastPair {
  name: string
  fgToken: string
  bgToken: string
  minRatio: number
}

export interface ContrastAuditResult {
  name: string
  fgToken: string
  bgToken: string
  ratio: number
  minRatio: number
  pass: boolean
}

export interface RadiusCheckResult {
  pass: boolean
  values: Record<string, number>
  error?: string
}

export const LIGHT_CONTRAST_PAIRS: ContrastPair[] = [
  { name: 'light primary text on bg', fgToken: '--color-text-primary', bgToken: '--color-bg', minRatio: 4.5 },
  { name: 'light primary text on surface', fgToken: '--color-text-primary', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light secondary text on bg', fgToken: '--color-text-secondary', bgToken: '--color-bg', minRatio: 4.5 },
  { name: 'light secondary text on surface', fgToken: '--color-text-secondary', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light brand text on surface', fgToken: '--color-brand-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light danger text on surface', fgToken: '--color-danger-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light success text on surface', fgToken: '--color-success-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light warning text on surface', fgToken: '--color-warning-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light info text on surface', fgToken: '--color-info-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light accent text on surface', fgToken: '--color-accent-text', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'light inverse text on brand-700', fgToken: '--color-text-inverse', bgToken: '--color-brand-700', minRatio: 4.5 },
  { name: 'light inverse text on sidebar-bg', fgToken: '--color-text-inverse', bgToken: '--color-sidebar-bg', minRatio: 4.5 },
  { name: 'light sidebar fg on sidebar-bg', fgToken: '--color-sidebar-fg', bgToken: '--color-sidebar-bg', minRatio: 4.5 },
  { name: 'light focus border on surface', fgToken: '--color-border-focus', bgToken: '--color-surface', minRatio: 3.0 },
  { name: 'light brand-600 on surface', fgToken: '--color-brand-600', bgToken: '--color-surface', minRatio: 3.0 },
]

export const DARK_CONTRAST_PAIRS: ContrastPair[] = [
  { name: 'dark primary text on bg', fgToken: '--color-text-primary', bgToken: '--color-bg', minRatio: 4.5 },
  { name: 'dark primary text on surface', fgToken: '--color-text-primary', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'dark secondary text on bg', fgToken: '--color-text-secondary', bgToken: '--color-bg', minRatio: 4.5 },
  { name: 'dark secondary text on surface', fgToken: '--color-text-secondary', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'dark muted fg on muted', fgToken: '--color-muted-foreground', bgToken: '--color-muted', minRatio: 4.5 },
  { name: 'dark muted fg on surface', fgToken: '--color-muted-foreground', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'dark primary on bg', fgToken: '--color-primary', bgToken: '--color-bg', minRatio: 4.5 },
  { name: 'dark primary on surface', fgToken: '--color-primary', bgToken: '--color-surface', minRatio: 4.5 },
  { name: 'dark inverse text on primary text', fgToken: '--color-text-inverse', bgToken: '--color-text-primary', minRatio: 4.5 },
  { name: 'dark primary UI on surface', fgToken: '--color-primary', bgToken: '--color-surface', minRatio: 3.0 },
]

const RADIUS_ORDER = ['--radius-sm', '--radius-md', '--radius-lg', '--radius-xl', '--radius-2xl'] as const

function extractBlock(cssText: string, selectorRegex: RegExp): string {
  const match = selectorRegex.exec(cssText)
  if (!match || match.index === undefined) return ''
  const openIdx = cssText.indexOf('{', match.index)
  if (openIdx === -1) return ''
  let depth = 0
  for (let i = openIdx; i < cssText.length; i += 1) {
    if (cssText[i] === '{') depth += 1
    else if (cssText[i] === '}') {
      depth -= 1
      if (depth === 0) return cssText.slice(openIdx + 1, i)
    }
  }
  return ''
}

function parseCustomProperties(block: string): Record<string, string> {
  const clean = block.replace(/\/\*[\s\S]*?\*\//g, '')
  const out: Record<string, string> = {}
  const re = /(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);/g
  let m: RegExpExecArray | null
  while ((m = re.exec(clean)) !== null) {
    out[m[1]] = m[2].trim()
  }
  return out
}

export function extractThemeTokens(cssText: string): {
  light: Record<string, string>
  dark: Record<string, string>
} {
  const light = parseCustomProperties(extractBlock(cssText, /@theme\s*\{/))
  const darkOverrides = parseCustomProperties(extractBlock(cssText, /(?:^|\n)\s*\.dark\s*\{/))
  return { light, dark: { ...light, ...darkOverrides } }
}

function hslToRgb(h: number, sPercent: number, lPercent: number): RgbColor {
  const hue = ((h % 360) + 360) % 360
  const s = sPercent / 100
  const l = lPercent / 100
  const c = (1 - Math.abs(2 * l - 1)) * s
  const x = c * (1 - Math.abs(((hue / 60) % 2) - 1))
  const m = l - c / 2
  let r1 = 0
  let g1 = 0
  let b1 = 0
  if (hue < 60) [r1, g1, b1] = [c, x, 0]
  else if (hue < 120) [r1, g1, b1] = [x, c, 0]
  else if (hue < 180) [r1, g1, b1] = [0, c, x]
  else if (hue < 240) [r1, g1, b1] = [0, x, c]
  else if (hue < 300) [r1, g1, b1] = [x, 0, c]
  else [r1, g1, b1] = [c, 0, x]
  return {
    r: Math.round((r1 + m) * 255),
    g: Math.round((g1 + m) * 255),
    b: Math.round((b1 + m) * 255),
  }
}

export function parseColorToRgb(raw: string): RgbColor {
  const value = raw.trim()
  const hexMatch = /^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.exec(value)
  if (hexMatch) {
    const hex = hexMatch[1]
    const full = hex.length === 3 ? hex.split('').map((ch) => ch + ch).join('') : hex
    return {
      r: parseInt(full.slice(0, 2), 16),
      g: parseInt(full.slice(2, 4), 16),
      b: parseInt(full.slice(4, 6), 16),
    }
  }
  const hslMatch = /^hsl\(\s*([0-9.]+)(?:deg)?[\s,]+([0-9.]+)%[\s,]+([0-9.]+)%(?:\s*\/\s*[0-9.]+%?)?\s*\)$/i.exec(value)
  if (hslMatch) {
    return hslToRgb(Number(hslMatch[1]), Number(hslMatch[2]), Number(hslMatch[3]))
  }
  throw new Error(`Unsupported color token value: ${raw}`)
}

function srgbToLinear(channel: number): number {
  const normalized = channel / 255
  return normalized <= 0.03928 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4
}

export function relativeLuminance(rgb: RgbColor): number {
  return 0.2126 * srgbToLinear(rgb.r) + 0.7152 * srgbToLinear(rgb.g) + 0.0722 * srgbToLinear(rgb.b)
}

export function contrastRatio(fg: RgbColor, bg: RgbColor): number {
  const l1 = relativeLuminance(fg)
  const l2 = relativeLuminance(bg)
  const lighter = Math.max(l1, l2)
  const darker = Math.min(l1, l2)
  return (lighter + 0.05) / (darker + 0.05)
}

export function auditContrastPairs(cssText: string): ContrastAuditResult[] {
  const { light, dark } = extractThemeTokens(cssText)
  const evaluate = (pairs: ContrastPair[], tokens: Record<string, string>): ContrastAuditResult[] =>
    pairs.map((pair) => {
      const fgRaw = tokens[pair.fgToken]
      const bgRaw = tokens[pair.bgToken]
      if (!fgRaw || !bgRaw) {
        return { ...pair, ratio: 0, pass: false }
      }
      const ratio = contrastRatio(parseColorToRgb(fgRaw), parseColorToRgb(bgRaw))
      return {
        ...pair,
        ratio: Number(ratio.toFixed(2)),
        pass: ratio >= pair.minRatio,
      }
    })
  return [...evaluate(LIGHT_CONTRAST_PAIRS, light), ...evaluate(DARK_CONTRAST_PAIRS, dark)]
}

function parseLengthPx(raw: string): number | null {
  const match = /^([0-9.]+)(px|rem)$/.exec(raw.trim())
  if (!match) return null
  const num = Number(match[1])
  return match[2] === 'rem' ? num * 16 : num
}

export function checkMonotonicRadius(cssText: string): RadiusCheckResult {
  const { light } = extractThemeTokens(cssText)
  const values: Record<string, number> = {}
  for (const token of RADIUS_ORDER) {
    const raw = light[token]
    const px = raw ? parseLengthPx(raw) : null
    if (px === null) {
      return { pass: false, values, error: `Missing or non-px/rem radius token: ${token}` }
    }
    values[token] = px
  }
  for (let i = 1; i < RADIUS_ORDER.length; i += 1) {
    const prev = RADIUS_ORDER[i - 1]
    const curr = RADIUS_ORDER[i]
    if (!(values[prev] < values[curr])) {
      return {
        pass: false,
        values,
        error: `Radius scale is not strictly monotonic: ${prev} (${values[prev]}px) >= ${curr} (${values[curr]}px)`,
      }
    }
  }
  return { pass: true, values }
}
