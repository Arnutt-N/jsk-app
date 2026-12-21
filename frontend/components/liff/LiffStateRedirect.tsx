'use client'

import { useEffect } from 'react'

export interface LiffStateRedirectProps {
  target: string | null | undefined
  fallback?: string
  liffReady?: boolean | Promise<unknown>
  onNavigate?: (safeTarget: string) => void
}

/**
 * Only permit single-slash relative same-origin paths so crafted liff.state
 * values cannot trigger open redirects via protocol-relative URLs or backslashes.
 */
export function sanitizeLiffRedirectTarget(
  rawTarget: string | null | undefined,
  fallback = '/liff',
): string {
  if (typeof rawTarget !== 'string') return fallback
  const trimmed = rawTarget.trim()
  if (!trimmed.startsWith('/')) return fallback
  if (trimmed.startsWith('//')) return fallback
  if (trimmed.includes('\\')) return fallback
  return trimmed
}

export function LiffStateRedirect({
  target,
  fallback = '/liff',
  liffReady,
  onNavigate,
}: LiffStateRedirectProps) {
  useEffect(() => {
    let cancelled = false
    const safeTarget = sanitizeLiffRedirectTarget(target, fallback)
    const navigate = () => {
      if (cancelled) return
      if (onNavigate) {
        onNavigate(safeTarget)
      } else {
        window.location.replace(safeTarget)
      }
    }

    if (liffReady === false) return
    if (liffReady === true) {
      navigate()
      return
    }
    const windowLiffReady =
      typeof window !== 'undefined'
        ? (window.liff as { ready?: Promise<unknown> } | undefined)?.ready
        : undefined
    const readyPromise = liffReady ?? windowLiffReady
    if (readyPromise && typeof readyPromise.then === 'function') {
      readyPromise.then(navigate).catch(() => {
        navigate()
      })
    } else {
      navigate()
    }

    return () => {
      cancelled = true
    }
  }, [target, fallback, liffReady, onNavigate])

  return null
}
