"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Alert } from '@/components/ui/Alert'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { LoadingSpinner } from '@/components/ui/LoadingSpinner'
import { Select } from '@/components/ui/Select'
import { ViewToggle } from '@/components/admin/ViewToggle'
import { CalendarDays, BellRing, ChevronLeft, ChevronRight, LayoutList, Pencil, Phone, Plus, RefreshCw, Search, UserMinus, UserPlus } from 'lucide-react'
import { ViewerHide, useIsViewer } from '@/components/admin/ViewerHide';
import { logger } from '@/lib/logger'
import { formatThaiDate } from '@/lib/format-date'
import { type CapturedQueryScope, shouldApplyQueryRefresh } from '@/lib/query-epoch'
import { topicLabel } from '@/lib/taxonomy'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { AssignModal } from '@/components/admin/AssignModal'
import { DatePresetFilter } from '@/components/admin/DatePresetFilter'
import { useDatePresetFilter } from '@/hooks/useDatePresetFilter'
import { EditContactDialog, WalkinBookingDialog } from '@/components/admin/WalkinBookingDialog'
import BookingMonthCalendar from '@/components/admin/BookingMonthCalendar'
import {
  BOOKING_STATUS_LABELS,
  BookingApiError,
  assignBooking,
  describeReminderStatus,
  fetchAdminAvailabilityRange,
  fetchAdminBookings,
  fetchBookingSettings,
  fetchBookingViewerSettings,
  fetchStaffDirectory,
  formatTime,
  resendBookingReminder,
  updateBookingStatus,
  type Booking,
  type BookingStatus,
  type DayAvailability,
} from '@/lib/booking'

const STATUS_FILTER_OPTIONS = [
  { value: '', label: 'ทุกสถานะ' },
  ...(Object.keys(BOOKING_STATUS_LABELS) as BookingStatus[]).map((status) => ({
    value: status,
    label: BOOKING_STATUS_LABELS[status],
  })),
]

const STATUS_VARIANT: Record<BookingStatus, 'success' | 'danger' | 'info' | 'warning'> = {
  CONFIRMED: 'success',
  CANCELLED: 'danger',
  COMPLETED: 'info',
  NOSHOW: 'warning',
}

// One full page from the API. "Next" shows when the page came back full,
// the same heuristic as the requests list.
const PAGE_SIZE = 100
// would silently re-take a seat another citizen may already hold.
const ACTIONS: { status: BookingStatus; label: string }[] = [
  { status: 'COMPLETED', label: 'มาแล้ว' },
  { status: 'NOSHOW', label: 'ไม่มา' },
  { status: 'CANCELLED', label: 'ยกเลิก' },
]

export default function AdminBookingsPage() {
  const isViewer = useIsViewer()
  const dateFilter = useDatePresetFilter()
  const { customStart, customEnd, params: dateParams, isBlocked } = dateFilter
  const [statusFilter, setStatusFilter] = useState<BookingStatus | ''>('')
  const [serviceTypeFilter, setServiceTypeFilter] = useState('')
  const [search, setSearch] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [page, setPage] = useState(0)
  const [bookings, setBookings] = useState<Booking[]>([])
  const [loading, setLoading] = useState(true)
  const [updatingId, setUpdatingId] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Missing in older saved settings means enabled (walkin, calendar).
  const [walkinEnabled, setWalkinEnabled] = useState(true)
  const [calendarEnabled, setCalendarEnabled] = useState(true)
  const [resendEnabled, setResendEnabled] = useState(true)
  const [resending, setResending] = useState<Booking | null>(null)
  const [confirmUncertainResend, setConfirmUncertainResend] = useState<{
    booking: Booking
    message: string
  } | null>(null)
  const [emailEnabled, setEmailEnabled] = useState(true)
  const [assignEnabled, setAssignEnabled] = useState(false)
  const [unassignedOnly, setUnassignedOnly] = useState(false)
  const [staffNames, setStaffNames] = useState<Map<number, string>>(new Map())
  const [assigning, setAssigning] = useState<Booking | null>(null)
  const [unassigning, setUnassigning] = useState<Booking | null>(null)
  const [view, setView] = useState<'list' | 'calendar'>('list')
  const [rangeByDate, setRangeByDate] = useState<Map<string, DayAvailability>>(new Map())
  const [loadingRange, setLoadingRange] = useState(false)
  const [serviceTypes, setServiceTypes] = useState<string[]>([])
  const [walkinOpen, setWalkinOpen] = useState(false)
  const [editing, setEditing] = useState<Booking | null>(null)

  const requestRef = useRef(0)
  const activeQueryKey = JSON.stringify({
    startDate: dateParams.start_date ?? null,
    endDate: dateParams.end_date ?? null,
    statusFilter,
    serviceTypeFilter,
    search: debouncedSearch.trim(),
    unassignedOnly,
    page,
  })
  const queryEpochRef = useRef(0)
  const queryScopeRef = useRef<CapturedQueryScope>({ epoch: 0, key: activeQueryKey })
  const latestLoadRef = useRef<() => Promise<void>>(async () => {})

  const load = useCallback(async () => {
    // The newest call owns the rows, error and loading indicator; older
    // responses still in flight are dropped on arrival.
    const req = ++requestRef.current
    // Reversed pair has no backend meaning; DatePresetFilter already tells
    // the user why, so skip the fetch.
    if (isBlocked) {
      setLoading(false)
      return
    }
    setLoading(true)
    setError(null)
    try {
      const rows = await fetchAdminBookings({
        startDate: dateParams.start_date,
        endDate: dateParams.end_date,
        status: statusFilter || undefined,
        serviceType: serviceTypeFilter || undefined,
        search: debouncedSearch.trim() || undefined,
        unassignedOnly: unassignedOnly || undefined,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE || undefined,
      })
      if (requestRef.current !== req) return
      setBookings(rows)
    } catch (err) {
      if (requestRef.current !== req) return
      logger.error('Failed to load bookings:', err)
      setError(err instanceof Error ? err.message : 'โหลดรายการจองไม่สำเร็จ')
    } finally {
      if (requestRef.current === req) setLoading(false)
    }
  }, [dateParams, isBlocked, statusFilter, serviceTypeFilter, debouncedSearch, unassignedOnly, page])

  // Same 500ms debounce as the requests list: each keystroke must not
  // become an API call. A filter change always restarts from the first page.
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedSearch(search)
      setPage(0)
    }, 500)
    return () => clearTimeout(timer)
  }, [search])

  useEffect(() => {
    latestLoadRef.current = load
    queryScopeRef.current = { epoch: queryEpochRef.current, key: activeQueryKey }
    const run = async () => {
      await load()
    }
    void run()
    return () => {
      requestRef.current += 1
      queryEpochRef.current += 1
    }
  }, [load, activeQueryKey])

  useEffect(() => {
    const loadSettings = async () => {
      if (isViewer) {
        try {
          const settings = await fetchBookingViewerSettings()
          setCalendarEnabled(settings.calendar_enabled ?? true)
          setEmailEnabled(settings.email_enabled ?? false)
          setServiceTypes(settings.service_types ?? [])
          setAssignEnabled(false)
        } catch (err) {
          logger.error('Failed to load viewer booking options:', err)
        }
        return
      }
      try {
        const settings = await fetchBookingSettings()
        setWalkinEnabled(settings.walkin_enabled ?? true)
        setCalendarEnabled(settings.calendar_enabled ?? true)
        setResendEnabled(settings.resend_enabled ?? true)
        setEmailEnabled(settings.email_enabled ?? false)
        const assignOn = settings.assign_enabled ?? false
        setAssignEnabled(assignOn)
        setServiceTypes(settings.service_types ?? [])
        if (assignOn) {
          try {
            const directory = await fetchStaffDirectory()
            setStaffNames(new Map(directory.map((entry) => [entry.id, entry.display_name])))
          } catch (err) {
            logger.error('Failed to load staff directory:', err)
          }
        }
      } catch (err) {
        logger.error('Failed to load booking settings:', err)
      }
    }
    void loadSettings()
  }, [isViewer])

  const handleStatus = async (booking: Booking, status: BookingStatus) => {
    setUpdatingId(booking.id)
    setError(null)
    try {
      const updated = await updateBookingStatus(booking.id, status)
      setBookings((current) => current.map((b) => (b.id === updated.id ? updated : b)))
    } catch (err) {
      logger.error('Failed to update booking status:', err)
      setError(err instanceof Error ? err.message : 'อัปเดตสถานะไม่สำเร็จ')
    } finally {
      setUpdatingId(null)
    }
  }

  const handleResend = async (booking: Booking, confirmUncertain = false) => {
    setUpdatingId(booking.id)
    setError(null)
    try {
      const updated = await resendBookingReminder(booking.id, { confirmUncertain })
      setBookings((current) => current.map((b) => (b.id === updated.id ? updated : b)))
      setResending(null)
      setConfirmUncertainResend(null)
    } catch (err) {
      if (
        !confirmUncertain &&
        err instanceof BookingApiError &&
        err.status === 409 &&
        err.message.includes('ยังไม่ชัดเจน')
      ) {
        setResending(null)
        setConfirmUncertainResend({ booking, message: err.message })
        return
      }
      logger.error('Failed to resend booking reminder:', err)
      setError(err instanceof Error ? err.message : 'ส่งเตือนซ้ำไม่สำเร็จ')
      setResending(null)
      setConfirmUncertainResend(null)
    } finally {
      setUpdatingId(null)
    }
  }

  const handleAssign = async (bookingId: number, staffId: number) => {
    setUpdatingId(bookingId)
    setError(null)
    try {
      const updated = await assignBooking(bookingId, staffId)
      setBookings((current) => current.map((b) => (b.id === updated.id ? updated : b)))
    } catch (err) {
      logger.error('Failed to assign booking:', err)
      setError(err instanceof Error ? err.message : 'มอบหมายคิวไม่สำเร็จ')
    } finally {
      setUpdatingId(null)
      setAssigning(null)
    }
  }

  const handleUnassign = async (booking: Booking) => {
    setUpdatingId(booking.id)
    setError(null)
    try {
      const updated = await assignBooking(booking.id, null)
      setBookings((current) => current.map((b) => (b.id === updated.id ? updated : b)))
    } catch (err) {
      logger.error('Failed to unassign booking:', err)
      setError(err instanceof Error ? err.message : 'ถอนการมอบหมายไม่สำเร็จ')
    } finally {
      setUpdatingId(null)
      setUnassigning(null)
    }
  }

  const rangeService = serviceTypeFilter || serviceTypes[0] || ''

  const handleVisibleMonthChange = useCallback(
    async (year: number, monthZeroBased: number) => {
      if (!rangeService) {
        setRangeByDate(new Map())
        return
      }
      const first = `${year}-${`${monthZeroBased + 1}`.padStart(2, '0')}-01`
      const lastDay = new Date(year, monthZeroBased + 1, 0).getDate()
      const last = `${year}-${`${monthZeroBased + 1}`.padStart(2, '0')}-${`${lastDay}`.padStart(2, '0')}`
      setLoadingRange(true)
      try {
        const range = await fetchAdminAvailabilityRange(rangeService, first, last)
        setRangeByDate(new Map(range.days.map((day) => [day.date, day])))
      } catch (err) {
        logger.error('Failed to load calendar fullness:', err)
        setRangeByDate(new Map())
      } finally {
        setLoadingRange(false)
      }
    },
    [rangeService],
  )

  const handleSelectDay = useCallback((iso: string) => {
    dateFilter.pinSingleDay(iso)
    setPage(0)
    setView('list')
  }, [dateFilter])

  const counts = useMemo(() => {
    const total = bookings.length
    const confirmed = bookings.filter((b) => b.status === 'CONFIRMED').length
    return { total, confirmed }
  }, [bookings])

  return (
    <div className="space-y-6 p-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-slate-100">คิวนัดหมาย</h1>
          <p className="mt-1 text-sm text-slate-500">
            {counts.total} รายการ · รอให้บริการ {counts.confirmed} รายการ
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="w-36">
            <Select
              size="sm"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as BookingStatus | '')
                setPage(0)
              }}
              options={STATUS_FILTER_OPTIONS}
            />
          </div>
          {serviceTypes.length > 0 && (
            <div className="w-44">
              <Select
                size="sm"
                value={serviceTypeFilter}
                onChange={(e) => {
                  setServiceTypeFilter(e.target.value)
                  setPage(0)
                }}
                options={[
                  { value: '', label: 'ทุกบริการ' },
                  ...serviceTypes.map((type) => ({ value: type, label: type })),
                ]}
              />
            </div>
          )}
          <Button variant="secondary" onClick={() => void load()} disabled={loading}>
            <RefreshCw className="mr-1 h-4 w-4" aria-hidden="true" />
            รีเฟรช
          </Button>
          {walkinEnabled && (
            <ViewerHide>
            <Button onClick={() => setWalkinOpen(true)}>
              <Plus className="mr-1 h-4 w-4" aria-hidden="true" />
              เพิ่มคิวนอก
            </Button>
            </ViewerHide>
          )}
        </div>
      </header>

      <div className="flex flex-wrap items-center gap-2">
        {calendarEnabled && (
          <ViewToggle
            options={[
              { value: 'list', label: 'รายการ', icon: <LayoutList className="h-3.5 w-3.5" aria-hidden="true" /> },
              { value: 'calendar', label: 'ปฏิทิน', icon: <CalendarDays className="h-3.5 w-3.5" aria-hidden="true" /> },
            ]}
            value={view}
            onChange={setView}
            ariaLabel="มุมมองคิวนัดหมาย"
          />
        )}
        <div className="w-64">
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={isViewer ? 'ค้นชื่อ หรือเลขคิว' : 'ค้นชื่อ เบอร์ หรือเลขคิว'}
            aria-label="ค้นหาการจอง"
            leftIcon={<Search className="h-4 w-4" aria-hidden="true" />}
          />
        </div>
        {debouncedSearch && (
          <span className="text-xs text-slate-400">ค้นหา: {debouncedSearch}</span>
        )}
        {assignEnabled && (
          <button
            type="button"
            onClick={() => {
              setUnassignedOnly((v) => !v)
              setPage(0)
            }}
            aria-pressed={unassignedOnly}
            className={unassignedOnly
              ? 'rounded-full bg-slate-900 px-3 py-1.5 text-xs font-medium text-white dark:bg-slate-100 dark:text-slate-900'
              : 'rounded-full border border-slate-200 px-3 py-1.5 text-xs text-slate-500 hover:text-slate-900 dark:border-slate-700 dark:hover:text-slate-100'}
          >
            ไร้ผู้รับ
          </button>
        )}
      </div>

      <div className="pt-4 border-t border-slate-200 dark:border-slate-700">
        <DatePresetFilter
          preset={dateFilter.datePreset}
          customStart={dateFilter.customStart}
          customEnd={dateFilter.customEnd}
          onPresetChange={(key) => { dateFilter.handlePresetChange(key); setPage(0); }}
          onCustomStartChange={(value) => { dateFilter.handleCustomStartChange(value); setPage(0); }}
          onCustomEndChange={(value) => { dateFilter.handleCustomEndChange(value); setPage(0); }}
          showClear={dateFilter.hasFilter || statusFilter !== '' || serviceTypeFilter !== '' || search !== ''}
          onClear={() => {
            dateFilter.clear()
            setStatusFilter('')
            setServiceTypeFilter('')
            setSearch('')
            setPage(0)
          }}
        />
      </div>

      {error && <Alert variant="danger">{error}</Alert>}

      {calendarEnabled && view === 'calendar' && (
        <BookingMonthCalendar
          key={customStart ? customStart.slice(0, 7) : 'all'}
          selectedDate={customStart && customStart === customEnd ? customStart : ''}
          rangeByDate={rangeByDate}
          loadingRange={loadingRange}
          rangeServiceLabel={rangeService || null}
          onSelectDay={handleSelectDay}
          onVisibleMonthChange={handleVisibleMonthChange}
        />
      )}

      {(view === 'list' || !calendarEnabled) && (loading ? (
        <div className="py-16 text-center">
          <LoadingSpinner />
        </div>
      ) : bookings.length === 0 ? (
        <p className="rounded-xl border border-dashed border-slate-200 py-16 text-center text-sm text-slate-400 dark:border-slate-700">
          {debouncedSearch
            ? 'ไม่พบรายการที่ตรงกับที่ค้นหา'
            : customStart || customEnd
              ? 'ไม่มีการจองในช่วงวันที่เลือก'
              : 'ไม่มีการจอง'}
        </p>
      ) : (
        <ul className="space-y-2">
          {bookings.map((booking) => {
            const reminderView = describeReminderStatus(booking)
            return (
            <li
              key={booking.id}
              className="flex flex-wrap items-center gap-4 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
            >
              <div className="min-w-[5rem]">
                <p className="text-lg font-bold tabular-nums text-slate-900 dark:text-slate-100">
                  {formatTime(booking.booking_time)}
                </p>
                <p className="text-xs text-slate-400">{booking.queue_number ?? '-'}</p>
              </div>

              <div className="min-w-[12rem] flex-1">
                <p className="font-medium text-slate-900 dark:text-slate-100">
                  {booking.contact_name || 'ไม่ระบุชื่อ'}
                </p>
                <p className="text-sm text-slate-500">
                  {topicLabel(booking.service_type, booking.service_topic)}
                </p>
                {booking.note && <p className="mt-1 text-xs text-slate-400">{booking.note}</p>}
                <div className="mt-1 space-y-0.5 text-xs">
                  <p
                    className={
                      reminderView.state === 'NOT_SENT'
                        ? 'text-danger-text dark:text-danger-light'
                        : reminderView.state === 'UNKNOWN'
                          ? 'text-warning-text dark:text-warning-light'
                          : 'text-slate-400'
                    }
                  >
                    {reminderView.primaryText}
                  </p>
                  {reminderView.priorConfirmedText && (
                    <p className="text-slate-400">{reminderView.priorConfirmedText}</p>
                  )}
                  {reminderView.channelSummary && (
                    <p className="text-slate-500">{reminderView.channelSummary}</p>
                  )}
                </div>
              </div>

              {booking.phone_number && (
                <a
                  href={`tel:${booking.phone_number}`}
                  className="flex items-center gap-1 text-sm text-slate-500 hover:text-slate-900 dark:hover:text-slate-100"
                >
                  <Phone className="h-3.5 w-3.5" aria-hidden="true" />
                  {booking.phone_number}
                </a>
              )}

              {assignEnabled && (
                <p className="text-xs text-slate-500">
                  ผู้รับผิดชอบ: {
                    booking.assigned_staff_id === null || booking.assigned_staff_id === undefined
                      ? 'ยังไม่มอบหมาย'
                      : (staffNames.get(booking.assigned_staff_id) ?? `เจ้าหน้าที่ #${booking.assigned_staff_id}`)
                  }
                </p>
              )}

              <Badge variant={STATUS_VARIANT[booking.status]}>
                {BOOKING_STATUS_LABELS[booking.status]}
              </Badge>
              <Badge variant={booking.email && emailEnabled ? 'info' : 'secondary'}>
                {booking.email && emailEnabled ? 'อีเมล' : 'LINE'}
              </Badge>

              {booking.status === 'CONFIRMED' && (
                <ViewerHide>
                <div className="flex gap-1">
                  {assignEnabled && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={updatingId === booking.id}
                      onClick={() => setAssigning(booking)}
                      aria-label={`มอบหมายคิว ${booking.queue_number ?? booking.id}`}
                    >
                      <UserPlus className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      มอบหมาย
                    </Button>
                  )}
                  {assignEnabled && booking.assigned_staff_id !== null && booking.assigned_staff_id !== undefined && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={updatingId === booking.id}
                      onClick={() => setUnassigning(booking)}
                      aria-label={`ถอนการมอบหมายคิว ${booking.queue_number ?? booking.id}`}
                    >
                      <UserMinus className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      ถอน
                    </Button>
                  )}
                  {resendEnabled && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={updatingId === booking.id}
                      onClick={() => setResending(booking)}
                      aria-label={`ส่งเตือนซ้ำคิว ${booking.queue_number ?? booking.id}`}
                    >
                      <BellRing className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      ส่งเตือนซ้ำ
                    </Button>
                  )}
                  {walkinEnabled && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={updatingId === booking.id}
                      onClick={() => setEditing(booking)}
                      aria-label={`แก้ไขข้อมูลผู้จองคิว ${booking.queue_number ?? booking.id}`}
                    >
                      <Pencil className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      แก้ข้อมูล
                    </Button>
                  )}
                  {ACTIONS.map((action) => (
                    <Button
                      key={action.status}
                      size="sm"
                      variant="secondary"
                      disabled={updatingId === booking.id}
                      onClick={() => void handleStatus(booking, action.status)}
                    >
                      {action.label}
                    </Button>
                  ))}
                </div>
                </ViewerHide>
              )}
            </li>
            )
          })}
        </ul>
      ))}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-slate-400">
          {customStart && customStart === customEnd
            ? `แสดงรายการของวันที่ ${formatThaiDate(customStart, { yearFormat: 'numeric' })}`
            : customStart || customEnd
              ? `แสดงรายการ${customStart ? `ตั้งแต่ ${formatThaiDate(customStart, { yearFormat: 'numeric' })}` : ''}${customEnd ? `ถึง ${formatThaiDate(customEnd, { yearFormat: 'numeric' })}` : ''}`
              : 'แสดงรายการทุกวัน'}
        </p>
        {(page > 0 || bookings.length >= PAGE_SIZE) && (
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={page === 0 || loading}
              onClick={() => setPage((p) => Math.max(0, p - 1))}
              aria-label="หน้าก่อน"
            >
              <ChevronLeft className="h-4 w-4" aria-hidden="true" />
            </Button>
            <span className="text-xs text-slate-500">หน้า {page + 1}</span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={bookings.length < PAGE_SIZE || loading}
              onClick={() => setPage((p) => p + 1)}
              aria-label="หน้าถัดไป"
            >
              <ChevronRight className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        )}
      </div>

      {walkinEnabled && (
        <WalkinBookingDialog
          open={walkinOpen}
          serviceTypes={serviceTypes}
          initialDate={customStart && customStart === customEnd ? customStart : ''}
          emailEnabled={emailEnabled}
          onClose={() => setWalkinOpen(false)}
          onCreated={() => {
            const capturedScope = { ...queryScopeRef.current }
            if (shouldApplyQueryRefresh(queryScopeRef.current, capturedScope)) {
              void load()
            } else {
              void latestLoadRef.current()
            }
          }}
        />
      )}
      <EditContactDialog
        booking={walkinEnabled ? editing : null}
        emailEnabled={emailEnabled}
        onClose={() => setEditing(null)}
        onUpdated={(updated) =>
          setBookings((current) => current.map((b) => (b.id === updated.id ? updated : b)))
        }
      />
      <ConfirmDialog
        isOpen={resending !== null}
        onClose={() => {
          if (updatingId === null) setResending(null)
        }}
        onConfirm={() => {
          if (resending) void handleResend(resending)
        }}
        title="ส่งเตือนซ้ำ"
        description={
          resending
            ? `ส่งข้อความเตือนให้${resending.contact_name || 'ผู้จอง'} (คิว ${resending.queue_number ?? resending.id}) อีกครั้งหรือไม่?`
            : undefined
        }
        confirmText="ส่งเตือน"
        isLoading={resending !== null && updatingId === resending.id}
      />
      <ConfirmDialog
        isOpen={confirmUncertainResend !== null}
        onClose={() => {
          if (updatingId === null) setConfirmUncertainResend(null)
        }}
        onConfirm={() => {
          if (confirmUncertainResend) {
            void handleResend(confirmUncertainResend.booking, true)
          }
        }}
        title="ยืนยันการส่งเตือนซ้ำ"
        description={confirmUncertainResend?.message}
        confirmText="ยืนยันส่งซ้ำ"
        variant="warning"
        isLoading={
          confirmUncertainResend !== null &&
          updatingId === confirmUncertainResend.booking.id
        }
      />
      {assignEnabled && assigning !== null && (
        <AssignModal
          isOpen
          onClose={() => {
            if (updatingId === null) setAssigning(null)
          }}
          onAssign={(staffId) => handleAssign(assigning.id, staffId)}
          currentAssigneeId={assigning.assigned_staff_id ?? undefined}
        />
      )}
      <ConfirmDialog
        isOpen={unassigning !== null}
        onClose={() => {
          if (updatingId === null) setUnassigning(null)
        }}
        onConfirm={() => {
          if (unassigning) void handleUnassign(unassigning)
        }}
        title="ถอนการมอบหมาย"
        description={
          unassigning
            ? `ถอนผู้รับผิดชอบคิว ${unassigning.queue_number ?? unassigning.id} หรือไม่?`
            : undefined
        }
        confirmText="ถอน"
        isLoading={unassigning !== null && updatingId === unassigning.id}
      />
    </div>
  )
}
