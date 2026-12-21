import { render, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { LiffStateRedirect, sanitizeLiffRedirectTarget } from '../LiffStateRedirect'

describe('sanitizeLiffRedirectTarget', () => {
  it('allows valid same-origin paths', () => {
    expect(sanitizeLiffRedirectTarget('/liff/booking')).toBe('/liff/booking')
    expect(sanitizeLiffRedirectTarget('/liff/request?step=2#top')).toBe('/liff/request?step=2#top')
    expect(sanitizeLiffRedirectTarget('/')).toBe('/')
  })

  it.each([
    '//evil.test',
    '/\\evil.test',
    '\\evil.test',
    'https://evil.test',
    'http://evil.test/liff',
    'javascript:alert(1)',
    'relative/path',
    '',
    null,
    undefined,
  ])('rejects unsafe target %j and returns fallback', (raw) => {
    expect(sanitizeLiffRedirectTarget(raw, '/liff')).toBe('/liff')
  })
})

describe('LiffStateRedirect', () => {
  it('waits for liffReady before navigating to a safe target', async () => {
    let resolveReady!: () => void
    const ready = new Promise<void>((resolve) => {
      resolveReady = resolve
    })
    const onNavigate = vi.fn()

    render(
      <LiffStateRedirect target="/liff/booking" liffReady={ready} onNavigate={onNavigate} />,
    )

    expect(onNavigate).not.toHaveBeenCalled()
    resolveReady()
    await waitFor(() => {
      expect(onNavigate).toHaveBeenCalledWith('/liff/booking')
    })
  })

  it.each(['//evil.test', '/\\evil.test'])(
    'redirects unsafe target %s to fallback',
    async (unsafeTarget) => {
      const onNavigate = vi.fn()

      render(
        <LiffStateRedirect target={unsafeTarget} fallback="/liff" liffReady={true} onNavigate={onNavigate} />,
      )

      await waitFor(() => {
        expect(onNavigate).toHaveBeenCalledWith('/liff')
      })
    },
  )

  it('does not navigate if unmounted before liffReady resolves', async () => {
    let resolveReady!: () => void
    const ready = new Promise<void>((resolve) => {
      resolveReady = resolve
    })
    const onNavigate = vi.fn()

    const { unmount } = render(
      <LiffStateRedirect target="/liff/booking" liffReady={ready} onNavigate={onNavigate} />,
    )
    unmount()
    resolveReady()
    await ready

    expect(onNavigate).not.toHaveBeenCalled()
  })
})
