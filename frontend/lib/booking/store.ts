import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  buildDateOptions,
  clipRangeWindow,
  fetchAvailability,
  fetchAvailabilityRange,
  type Availability,
  type DayAvailability,
} from '@/lib/booking'
import { API_BASE } from '@/lib/constants/api'
import { logger } from '@/lib/logger'
import type { TaxonomyTable } from '@/lib/taxonomy'

import { createDraftStore, type BookingDraft, type DraftAction } from './draft'

export interface BookingOptions {
  service_types: string[]
  /** The shared details under each open type. */
  service_topics: TaxonomyTable
  advance_days: number
  blackout_dates: string[]
  /** Range cap the backend advertises; the local 62 is only the fallback. */
  max_range_days?: number
  /** Upcoming-queue cap the backend enforces; missing falls back to 3. */
  max_upcoming_bookings?: number
  /** Email channel advertised; missing means OFF (fail-closed). */
  email_enabled?: boolean
}

export type FetchStatus = 'idle' | 'loading' | 'ready' | 'failed'

export interface BookingStore {
  draft: BookingDraft
  dispatch: (action: DraftAction) => void
  options: BookingOptions | null
  /** Ask again what is open for booking, after the server refused a choice. */
  reloadOptions: () => void
  dateOptions: string[]
  availability: Availability | null
  loadingSlots: boolean
  rangeInfo: Map<string, DayAvailability> | null
  error: string | null
  setError: (message: string | null) => void
  loadSlots: (service: string, date: string, opts?: { force?: boolean }) => Promise<void>
}

// A draft transition owns the fetched data it invalidates: a service change
// drops slots and the day strip, a date change drops slots, so a cleared
// section can never render a stale grid underneath.
function clearsSlots(action: DraftAction): boolean {
  return (
    action.type === 'draft/reset' ||
    action.type === 'service/set' ||
    action.type === 'date/set' ||
    (action.type === 'section/clear' &&
      (action.section === 'service' || action.section === 'date'))
  )
}

function clearsRange(action: DraftAction): boolean {
  return (
    action.type === 'draft/reset' ||
    action.type === 'service/set' ||
    (action.type === 'section/clear' && action.section === 'service')
  )
}

export function useBookingStore({
  idToken,
  confirmed,
}: {
  idToken: string | null
  confirmed: boolean
}): BookingStore {
  const [store] = useState(() => createDraftStore())
  const [draft, setDraft] = useState<BookingDraft>(() => store.getDraft())
  const [options, setOptions] = useState<BookingOptions | null>(null)
  const [optionsRequest, setOptionsRequest] = useState(0)
  const reloadOptions = useCallback(() => setOptionsRequest((n) => n + 1), [])
  const [rangeByDate, setRangeByDate] = useState<Map<string, DayAvailability> | null>(null)
  const [rangeStatus, setRangeStatus] = useState<FetchStatus>('idle')
  const [slots, setSlots] = useState<Availability | null>(null)
  const [slotsStatus, setSlotsStatus] = useState<FetchStatus>('idle')
  // Preselect fires once per service choice: a cleared date must stay
  // cleared instead of being re-picked behind the citizen's back. Only a
  // full reset re-arms it.
  const [preselected, setPreselected] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Newest slot request wins; a slow superseded fetch must not overwrite the
  // current grid with another day's slots.
  const latestSlotKeyRef = useRef<string>('')

  const dispatch = useCallback(
    (action: DraftAction) => {
      setDraft(store.dispatch(action))
      if (action.type === 'draft/reset') setPreselected(null)
      if (clearsSlots(action)) {
        setSlots(null)
        setSlotsStatus('idle')
      }
      if (clearsRange(action)) {
        setRangeByDate(null)
        setRangeStatus('idle')
      }
    },
    [store],
  )

  const loadSlots = useCallback(
    async (service: string, date: string, { force = false } = {}) => {
      if (!idToken) return
      const key = `${service}|${date}`
      latestSlotKeyRef.current = key
      if (!force) {
        const cached = store.getSlots(key)
        if (cached) {
          setSlots(cached)
          setSlotsStatus('ready')
          return
        }
      }
      setSlotsStatus('loading')
      setError(null)
      try {
        const loaded = await fetchAvailability(idToken, service, date)
        store.setSlots(key, loaded)
        if (latestSlotKeyRef.current !== key) return
        setSlots(loaded)
        setSlotsStatus('ready')
      } catch (err) {
        logger.error('Failed to load availability:', err)
        if (latestSlotKeyRef.current !== key) return
        setError(err instanceof Error ? err.message : 'โหลดช่วงเวลาไม่สำเร็จ')
        setSlots(null)
        setSlotsStatus('failed')
      }
    },
    [idToken, store],
  )

  useEffect(() => {
    if (!idToken) return
    let cancelled = false
    const loadOptions = async () => {
      try {
        const res = await fetch(`${API_BASE}/liff/bookings/options`, {
          headers: { 'X-Liff-Id-Token': idToken },
        })
        if (!res.ok) {
          const body = await res.json().catch(() => null)
          throw new Error(body?.detail ?? 'ระบบจองคิวยังไม่เปิดให้บริการ')
        }
        const loaded: BookingOptions = await res.json()
        if (cancelled) return
        setError(null)
        setOptions(loaded)
        const restored = store.getDraft().service
        if (restored && !loaded.service_types.includes(restored)) {
          dispatch({ type: 'section/clear', section: 'service' })
        } else if (!restored && loaded.service_types.length === 1) {
          dispatch({ type: 'service/set', service: loaded.service_types[0] })
        }
      } catch (err) {
        logger.error('Failed to load booking options:', err)
        if (!cancelled) {
          setError(err instanceof Error ? err.message : 'เกิดข้อผิดพลาด')
        }
      }
    }
    void loadOptions()
    return () => {
      cancelled = true
    }
  }, [dispatch, idToken, optionsRequest, store])

  const dateOptions = useMemo(() => {
    if (!options) return []
    return buildDateOptions(new Date(), options.advance_days, options.blackout_dates)
  }, [options])

  const service = draft.service

  useEffect(() => {
    if (!idToken || !service || confirmed || dateOptions.length === 0) return
    let cancelled = false
    // The backend caps the window (max_range_days from /options; 62 is only
    // the fallback) and advance_days is admin-editable, so it can exceed the
    // cap — clip the request by calendar span from the first day. Chips
    // beyond the clip have no day info and stay enabled (fail-open).
    const clipped = clipRangeWindow(dateOptions, options?.max_range_days)
    const last = clipped[clipped.length - 1] ?? dateOptions[0]
    fetchAvailabilityRange(idToken, service, dateOptions[0], last)
      .then((range) => {
        if (cancelled) return
        setRangeByDate(new Map(range.days.map((day) => [day.date, day])))
        setRangeStatus('ready')
      })
      .catch((err) => {
        logger.error('Failed to load availability range:', err)
        if (cancelled) return
        setRangeByDate(null)
        setRangeStatus('failed')
      })
    return () => {
      cancelled = true
    }
  }, [confirmed, dateOptions, idToken, options, service])

  // The nearest bookable day loads itself, so the slot grid is already on
  // screen by the time the citizen looks for it.
  // Pure decision, computed during render so the effect below has no setState.
  const firstBookable = useMemo(() => {
    if (!service || draft.date || confirmed || dateOptions.length === 0) return null
    if (rangeStatus !== 'ready' && rangeStatus !== 'failed') return null
    if (preselected === service) return null
    const pick = dateOptions.find((iso) => {
      const info = rangeByDate?.get(iso)
      return Boolean(info?.is_open && info.remaining > 0)
    })
    return pick ?? dateOptions[0]
  }, [confirmed, dateOptions, draft.date, preselected, rangeByDate, rangeStatus, service])

  // `setPreselected` during render makes `preselected === service` true on the
  // next pass, so this fires exactly once per service choice.
  if (firstBookable && service) {
    setPreselected(service)
    dispatch({ type: 'date/set', date: firstBookable })
  }

  // Cold open with a saved draft reloads its slots once; the idle → loading
  // transition is the guard, so no once-ref is needed.
  // The fetch is inlined here because `loadSlots` is a component-scoped
  // useCallback that setStates — calling it from the effect body is what the
  // rule rejects. `loadSlots` itself is unchanged for the UI's call sites.
  useEffect(() => {
    if (!idToken || !options || confirmed) return
    if (!service || !draft.date || slotsStatus !== 'idle') return
    const svc = service
    const day = draft.date
    const key = `${svc}|${day}`
    latestSlotKeyRef.current = key
    void (async () => {
      setSlotsStatus('loading')
      setError(null)
      try {
        const loaded = await fetchAvailability(idToken, svc, day)
        if (!idToken || latestSlotKeyRef.current !== key) return
        store.setSlots(key, loaded)
        setSlots(loaded)
        setSlotsStatus('ready')
      } catch (err) {
        logger.error('Failed to load availability:', err)
        if (latestSlotKeyRef.current !== key) return
        setError(err instanceof Error ? err.message : 'โหลดช่วงเวลาไม่สำเร็จ')
        setSlots(null)
        setSlotsStatus('failed')
      }
    })()
  }, [confirmed, draft.date, idToken, options, service, slotsStatus, store])

  return {
    draft,
    dispatch,
    options,
    reloadOptions,
    dateOptions,
    availability: slots,
    loadingSlots: slotsStatus === 'loading',
    rangeInfo: rangeByDate,
    error,
    setError,
    loadSlots,
  }
}
