import { readFileSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  auditContrastPairs,
  checkMonotonicRadius,
  contrastRatio,
  parseColorToRgb,
} from '../contrast-pairs'

const globalsCss = readFileSync(path.resolve(__dirname, '../../../app/globals.css'), 'utf8')

describe('design contrast pairs and radius scale', () => {
  it('computes 21:1 for pure black on pure white', () => {
    const ratio = contrastRatio(parseColorToRgb('#000000'), parseColorToRgb('#ffffff'))
    expect(ratio).toBeCloseTo(21, 2)
  })

  it('passes WCAG contrast thresholds across light and dark tokens in globals.css', () => {
    const results = auditContrastPairs(globalsCss)
    expect(results.length).toBeGreaterThanOrEqual(20)
    const failures = results.filter((item) => !item.pass)
    expect(failures).toEqual([])
  })

  it('keeps border-radius tokens strictly monotonic in globals.css', () => {
    const result = checkMonotonicRadius(globalsCss)
    expect(result.pass).toBe(true)
    expect(result.error).toBeUndefined()
  })

  it('rejects inverted border-radius tokens', () => {
    const brokenCss = `@theme {
      --radius-sm: 8px;
      --radius-md: 6px;
      --radius-lg: 8px;
      --radius-xl: 12px;
      --radius-2xl: 16px;
    }`
    const result = checkMonotonicRadius(brokenCss)
    expect(result.pass).toBe(false)
    expect(result.error).toContain('--radius-sm')
  })
})
