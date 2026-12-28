import { useCallback, useEffect, useRef, useState } from 'react'

import { BookingApiError, fetchMyBookings, type Booking } from '@/lib/booking'
import { logger } from '@/lib/logger'

export type MyBookingsStatus = 'ready' | 'offline' | 'expired'
export type MyBookingsViewStatus = MyBookingsStatus | 'loading'

export interface MyBookingsView {
  bookings: Booking[]
  status: MyBookingsViewStatus
  refresh: () => void
  applyOptimistic: (next: Booking[]) => void
}

/** The signed-in citizen's confirmed future queues, refreshed on resume.
 *
 * Resumes matter because a chat booking or a cancellation happens in another
 * LIFF window: without visibilitychange, reopening this page shows yesterday's
 * list and the wrong cap.
 */
export function useMyBookings(idToken: string | null): MyBookingsView {
  const [bookings, setBookings] = useState<Booking[]>([])
  // null until the first answer lands, which is the loading state the UI shows
  // without a setState inside the effect body.
  const [loaded, setLoaded] = useState<MyBookingsStatus | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const seqRef = useRef(0)

  const refresh = useCallback(() => setRefreshKey((n) => n + 1), [])
  const applyOptimistic = useCallback((next: Booking[]) => {
    setBookings(next)
    setLoaded('ready')
  }, [])

  useEffect(() => {
    if (!idToken) return
    let cancelled = false
    const seq = ++seqRef.current
    void fetchMyBookings(idToken)
      .then((list) => {
        if (cancelled || seqRef.current !== seq) return
        const upcoming = list
          .filter((b) => b.status === 'CONFIRMED')
          .sort((a, b) =>
            `${a.booking_date}T${a.booking_time}`.localeCompare(`${b.booking_date}T${b.booking_time}`),
          )
        setBookings(upcoming)
        setLoaded('ready')
      })
      .catch((err: unknown) => {
        if (cancelled || seqRef.current !== seq) return
        logger.error('Failed to load my bookings:', err)
        const code = err instanceof BookingApiError ? err.status : 0
        setLoaded(code === 401 || code === 403 ? 'expired' : 'offline')
      })
    return () => {
      cancelled = true
    }
  }, [idToken, refreshKey])

  useEffect(() => {
    if (!idToken) return
    const onResume = () => {
      if (document.visibilityState === 'visible') setRefreshKey((n) => n + 1)
    }
    document.addEventListener('visibilitychange', onResume)
    window.addEventListener('online', onResume)
    return () => {
      document.removeEventListener('visibilitychange', onResume)
      window.removeEventListener('online', onResume)
    }
  }, [idToken])

  return { bookings, status: loaded ?? 'loading', refresh, applyOptimistic }
}
