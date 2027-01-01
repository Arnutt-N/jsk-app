/**
 * Shared types and pure helpers for appointment booking.
 *
 * The formatting and grouping logic lives here rather than inside the pages so
 * it can be tested directly — Buddhist-era dates and the bookable-date window
 * are easy to get subtly wrong and hard to assert on through rendered DOM.
 */
import { API_BASE } from '@/lib/constants/api'
import { logger } from '@/lib/logger'
import {
  formatThaiDate as baseFormatThaiDate,
  formatThaiDateTime,
  type FormatThaiDateOptions,
} from '@/lib/format-date'

export type ReminderUnit = 'DAY' | 'HOUR'

export type BookingStatus = 'CONFIRMED' | 'CANCELLED' | 'COMPLETED' | 'NOSHOW'

export type ReminderOutcomeState = 'SENT' | 'UNKNOWN' | 'NOT_SENT'

export interface ReminderStatusView {
  state: ReminderOutcomeState | 'NONE'
  primaryText: string
  priorConfirmedText: string | null
  channelSummary: string | null
}

export interface Slot {
  time: string // "09:30:00"
  capacity: number
  booked: number
  remaining: number
  is_full: boolean
}

export interface Availability {
  service_type: string
  date: string // ISO "2026-08-19"
  slots: Slot[]
}

export interface DayAvailability {
  date: string // ISO "2026-08-19"
  is_open: boolean
  remaining: number
}

export interface AvailabilityRange {
  service_type: string
  days: DayAvailability[]
}

export interface Booking {
  id: number
  service_type: string
  /** Detail under the type; empty on bookings made before it was asked. */
  service_topic?: string | null
  booking_date: string
  booking_time: string
  queue_number: string | null
  status: BookingStatus
  contact_name: string | null
  phone_number: string | null
  note: string | null
  reminder_sent_at: string | null
  // Failure marker from a definite provider refusal. Present on payloads from
  // the updated backend; absent on older ones - both mean "no known failure".
  reminder_failed_at?: string | null
  reminder_latest_outcome?: ReminderOutcomeState | null
  reminder_latest_at?: string | null
  reminder_email_outcome?: ReminderOutcomeState | null
  reminder_email_sent_at?: string | null
  reminder_line_outcome?: ReminderOutcomeState | null
  reminder_line_sent_at?: string | null
  assigned_staff_id: number | null
  email: string | null
}

export interface BookingSettings {
  enabled: boolean
  service_types: string[]
  slot_minutes: number
  slot_capacity: number
  advance_days: number
  blackout_dates: string[]
  reminder_enabled: boolean
  reminder_lead_value: number
  reminder_lead_unit: ReminderUnit
  // Absent in payloads saved before the toggle existed — treat missing as enabled.
  walkin_enabled?: boolean
  calendar_enabled?: boolean
  resend_enabled?: boolean
  assign_enabled?: boolean
  email_enabled?: boolean
  line_enabled?: boolean
}

export const BOOKING_STATUS_LABELS: Record<BookingStatus, string> = {
  CONFIRMED: 'ยืนยันแล้ว',
  CANCELLED: 'ยกเลิก',
  COMPLETED: 'มาตามนัดแล้ว',
  NOSHOW: 'ไม่มาตามนัด',
}

export const THAI_MONTHS_SHORT = [
  'ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.',
  'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.',
]

const THAI_DAYS_SHORT = ['อา.', 'จ.', 'อ.', 'พ.', 'พฤ.', 'ศ.', 'ส.']

/** Parse an ISO date string as a *local* date, avoiding UTC shift. */
export function parseISODate(iso: string): Date {
  const [year, month, day] = iso.split('-').map(Number)
  return new Date(year, month - 1, day)
}

export function toISODate(date: Date): string {
  const month = `${date.getMonth() + 1}`.padStart(2, '0')
  const day = `${date.getDate()}`.padStart(2, '0')
  return `${date.getFullYear()}-${month}-${day}`
}

/**
 * Re-exports central Thai date formatter preserving legacy booking formatting
 * (unpadded single-digit days like '19 ส.ค. 2569' and '-' fallback) with optional overrides.
 */
export function formatThaiDate(
  iso: string | Date | null | undefined,
  options?: FormatThaiDateOptions,
): string {
  if (!iso) return '-';
  return baseFormatThaiDate(iso, { dayFormat: 'numeric', fallback: '-', ...options });
}

export function formatThaiWeekday(iso: string): string {
  const date = parseISODate(iso)
  return Number.isNaN(date.getTime()) ? '' : THAI_DAYS_SHORT[date.getDay()]
}

/** "09:30:00" -> "09:30". Tolerates a value that is already trimmed. */
export function formatTime(value: string): string {
  if (!value) return '-'
  return value.slice(0, 5)
}

/**
 * The dates a citizen may pick: today through `advanceDays` ahead, minus any
 * blackout date. Returned as ISO strings so they compare and key cleanly.
 */
export function buildDateOptions(
  today: Date,
  advanceDays: number,
  blackoutDates: readonly string[] = [],
): string[] {
  const blocked = new Set(blackoutDates)
  const options: string[] = []
  for (let offset = 0; offset <= advanceDays; offset += 1) {
    const candidate = new Date(today.getFullYear(), today.getMonth(), today.getDate() + offset)
    const iso = toISODate(candidate)
    if (!blocked.has(iso)) options.push(iso)
  }
  return options
}

/**
 * Fallback range cap for `clipRangeWindow` when `/options` does not advertise
 * one (older backends). The live value is the backend's `max_range_days`
 * served from `/options` — the backend is the single source of the cap.
 */
export const MAX_AVAILABILITY_RANGE_DAYS = 62

/** ISO date + `days`, computed in local time so it never drifts through UTC. */
function addDaysISO(iso: string, days: number): string {
  const shifted = parseISODate(iso)
  shifted.setDate(shifted.getDate() + days)
  return toISODate(shifted)
}

/**
 * The largest slice of `dateOptions` the range endpoint accepts.
 *
 * `dateOptions` excludes blackout dates, so its *length* is not its *span* —
 * with blackouts in a long admin window, the 63rd entry can sit far more
 * than 62 calendar days from the first. Clip by calendar distance from the
 * first day, never by count, or the request exceeds the backend cap and the
 * whole range fetch (silently) fails. ISO dates compare lexicographically,
 * so the filter needs no Date objects.
 *
 * `maxRangeDays` is the backend-advertised cap from `/options`; the exported
 * constant is only a fallback when that value is missing or invalid.
 */
export function clipRangeWindow(
  dateOptions: readonly string[],
  maxRangeDays?: number,
): string[] {
  if (dateOptions.length === 0) return []
  // An older backend does not advertise the cap, and a malformed value must
  // not silently empty the window — fall back to the local constant.
  const cap =
    maxRangeDays !== undefined && Number.isFinite(maxRangeDays) && maxRangeDays > 0
      ? maxRangeDays
      : MAX_AVAILABILITY_RANGE_DAYS
  const limit = addDaysISO(dateOptions[0], cap)
  return dateOptions.filter((iso) => iso <= limit)
}

/** Split slots at noon so a long day does not render as one endless column. */
export function groupSlotsByPeriod(slots: readonly Slot[]): {
  morning: Slot[]
  afternoon: Slot[]
} {
  const morning: Slot[] = []
  const afternoon: Slot[] = []
  for (const slot of slots) {
    const hour = Number(slot.time.slice(0, 2))
    if (hour < 12) morning.push(slot)
    else afternoon.push(slot)
  }
  return { morning, afternoon }
}

/** Plain-language summary of the reminder setting, for the admin screen. */
export function describeReminder(settings: {
  reminder_enabled: boolean
  reminder_lead_value: number
  reminder_lead_unit: ReminderUnit
}): string {
  if (!settings.reminder_enabled) return 'ปิดการแจ้งเตือนล่วงหน้า'
  const unit = settings.reminder_lead_unit === 'DAY' ? 'วัน' : 'ชั่วโมง'
  return `แจ้งเตือนล่วงหน้า ${settings.reminder_lead_value} ${unit} ก่อนถึงเวลานัด`
}

const CHANNEL_OUTCOME_LABELS: Record<ReminderOutcomeState, string> = {
  SENT: 'สำเร็จ',
  UNKNOWN: 'ไม่แน่นอน',
  NOT_SENT: 'ไม่สำเร็จ',
}

function buildChannelSummary(booking: Booking): string | null {
  const emailOut = booking.reminder_email_outcome ?? null
  const lineOut = booking.reminder_line_outcome ?? null
  if (!emailOut || !lineOut || emailOut === lineOut) return null
  return `อีเมล: ${CHANNEL_OUTCOME_LABELS[emailOut]} / LINE: ${CHANNEL_OUTCOME_LABELS[lineOut]}`
}

/** Resolve distinct reminder state from per-channel & latest scalars without conflating refused resends with uncertain ones. */
export function describeReminderStatus(booking: Booking): ReminderStatusView {
  const latestOutcome = booking.reminder_latest_outcome ?? null
  const latestAt = booking.reminder_latest_at ?? null
  const sentAt = booking.reminder_sent_at ?? null
  const failedAt = booking.reminder_failed_at ?? null
  const channelSummary = buildChannelSummary(booking)

  let state: ReminderOutcomeState | 'NONE'
  if (latestOutcome) {
    state = latestOutcome
  } else if (sentAt && failedAt) {
    state = 'UNKNOWN'
  } else if (sentAt) {
    state = 'SENT'
  } else if (failedAt) {
    state = 'NOT_SENT'
  } else {
    return {
      state: 'NONE',
      primaryText: 'ยังไม่เคยเตือน',
      priorConfirmedText: null,
      channelSummary,
    }
  }

  if (state === 'SENT') {
    const stamp = latestAt ?? sentAt
    return {
      state,
      primaryText: stamp ? `เตือนแล้ว ${formatThaiDateTime(stamp)}` : 'เตือนแล้ว',
      priorConfirmedText: null,
      channelSummary,
    }
  }

  const priorConfirmedText =
    sentAt && (!latestAt || sentAt !== latestAt) && (state === 'NOT_SENT' || latestOutcome === 'UNKNOWN')
      ? `เตือนสำเร็จก่อนหน้า ${formatThaiDateTime(sentAt)}`
      : null

  if (state === 'UNKNOWN') {
    const stamp = latestAt ?? failedAt ?? sentAt
    return {
      state,
      primaryText: stamp ? `ผลการส่งไม่แน่นอน ${formatThaiDateTime(stamp)}` : 'ผลการส่งไม่แน่นอน',
      priorConfirmedText,
      channelSummary,
    }
  }

  const stamp = latestAt ?? failedAt
  const primaryText = sentAt
    ? (stamp ? `ส่งเตือนซ้ำไม่สำเร็จ ${formatThaiDateTime(stamp)}` : 'ส่งเตือนซ้ำไม่สำเร็จ')
    : (stamp ? `ส่งเตือนไม่สำเร็จ (ลองใหม่ได้) ${formatThaiDateTime(stamp)}` : 'ส่งเตือนไม่สำเร็จ (ลองใหม่ได้)')
  return {
    state,
    primaryText,
    priorConfirmedText,
    channelSummary,
  }
}

export class BookingApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'BookingApiError'
    this.status = status
  }
}

// --- API -------------------------------------------------------------------

const LIFF_BASE = `${API_BASE}/liff/bookings`
const ADMIN_BASE = `${API_BASE}/admin/bookings`

async function readError(res: Response, fallback: string): Promise<string> {
  try {
    const body = await res.json()
    return typeof body?.detail === 'string' ? body.detail : fallback
  } catch {
    return fallback
  }
}

function liffHeaders(idToken: string): HeadersInit {
  return { 'Content-Type': 'application/json', 'X-Liff-Id-Token': idToken }
}

export async function fetchAvailability(
  idToken: string,
  serviceType: string,
  date: string,
): Promise<Availability> {
  const query = new URLSearchParams({ service_type: serviceType, date })
  const res = await fetch(`${LIFF_BASE}/availability?${query}`, {
    headers: liffHeaders(idToken),
  })
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดช่วงเวลาที่ว่างได้'))
  return res.json()
}

/** Per-day open/full status for a window — lets the strip disable closed/full
 * days before the citizen taps them. No per-slot detail; that stays with
 * `fetchAvailability` for the selected day. */
export async function fetchAvailabilityRange(
  idToken: string,
  serviceType: string,
  from: string,
  to: string,
): Promise<AvailabilityRange> {
  const query = new URLSearchParams({ service_type: serviceType, from, to })
  const res = await fetch(`${LIFF_BASE}/availability/range?${query}`, {
    headers: liffHeaders(idToken),
  })
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดวันที่เปิดให้จองได้'))
  return res.json()
}

export async function fetchAdminAvailabilityRange(
  serviceType: string,
  from: string,
  to: string,
): Promise<AvailabilityRange> {
  const query = new URLSearchParams({ service_type: serviceType, from, to })
  const res = await fetch(`${ADMIN_BASE}/availability/range?${query}`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดความเต็มของปฏิทินได้'))
  return res.json()
}

export interface SubmittedBooking {
  booking: Booking
  /** An earlier try was saved, but the details differ or it is no longer confirmed. */
  isConflict: boolean
}

function unknownOutcome(cause: unknown): BookingApiError {
  logger.error('Booking outcome unknown:', cause)
  return new BookingApiError(
    'การเชื่อมต่อขัดข้อง ยังไม่ทราบว่าจองสำเร็จหรือไม่ กรุณาดูรายการคิวของท่านก่อน หากยังไม่มีคิวนี้ ให้กดยืนยันการจองอีกครั้ง ระบบจะไม่จองซ้ำ',
    0,
  )
}

/** Send the same key until a booking comes back: the server then never books twice. */
export async function submitBooking(
  idToken: string,
  payload: {
    idempotency_key: string
    service_type: string
    service_topic?: string | null
    booking_date: string
    booking_time: string
    contact_name?: string | null
    phone_number?: string | null
    note?: string | null
    email?: string | null
  },
): Promise<SubmittedBooking> {
  let res: Response
  let body: unknown
  try {
    res = await fetch(LIFF_BASE, {
      method: 'POST',
      headers: liffHeaders(idToken),
      body: JSON.stringify(payload),
    })
    body = await res.json()
  } catch (err) {
    throw unknownOutcome(err)
  }
  // The server can fail after it saved the booking, so a 500 says nothing either.
  if (res.status === 500) throw unknownOutcome(res.status)
  if (res.status === 429) {
    throw new BookingApiError('ส่งคำขอบ่อยเกินไป กรุณารอสักครู่แล้วกดยืนยันการจองอีกครั้ง', res.status)
  }
  if (res.ok) return { booking: body as Booking, isConflict: false }
  const detail = (body as { detail?: string | { code?: string; booking?: Booking } } | null)?.detail
  if (typeof detail === 'object' && detail?.code === 'BOOKING_ALREADY_SAVED' && detail.booking) {
    return { booking: detail.booking, isConflict: true }
  }
  throw new BookingApiError(typeof detail === 'string' ? detail : 'จองคิวไม่สำเร็จ', res.status)
}

export async function fetchMyBookings(idToken: string): Promise<Booking[]> {
  const res = await fetch(`${LIFF_BASE}/me`, { headers: liffHeaders(idToken) })
  if (!res.ok) throw new BookingApiError(await readError(res, 'ไม่สามารถโหลดคิวของคุณได้'), res.status)
  return res.json()
}

export async function cancelBooking(idToken: string, bookingId: number): Promise<Booking> {
  const res = await fetch(`${LIFF_BASE}/${bookingId}/cancel`, {
    method: 'POST',
    headers: liffHeaders(idToken),
  })
  if (!res.ok) throw new Error(await readError(res, 'ยกเลิกการจองไม่สำเร็จ'))
  return res.json()
}

export async function updateBookingContact(
  idToken: string,
  bookingId: number,
  payload: {
    contact_name?: string | null
    phone_number?: string | null
    note?: string | null
    email?: string | null
  },
): Promise<Booking> {
  const res = await fetch(`${LIFF_BASE}/${bookingId}`, {
    method: 'PATCH',
    headers: liffHeaders(idToken),
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error(await readError(res, 'แก้ไขข้อมูลไม่สำเร็จ'))
  return res.json()
}

export async function fetchAdminBookings(params: {
  startDate?: string
  endDate?: string
  status?: BookingStatus
  serviceType?: string
  search?: string
  unassignedOnly?: boolean
  limit?: number
  offset?: number
}): Promise<Booking[]> {
  const query = new URLSearchParams()
  if (params.startDate) query.set('start_date', params.startDate)
  if (params.endDate) query.set('end_date', params.endDate)
  if (params.status) query.set('status', params.status)
  if (params.serviceType) query.set('service_type', params.serviceType)
  if (params.search) query.set('q', params.search)
  if (params.unassignedOnly) query.set('unassigned_only', 'true')
  if (params.limit !== undefined) query.set('limit', String(params.limit))
  if (params.offset) query.set('offset', String(params.offset))
  const res = await fetch(`${ADMIN_BASE}?${query}`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดรายการจองได้'))
  return res.json()
}

export async function updateBookingStatus(
  bookingId: number,
  status: BookingStatus,
): Promise<Booking> {
  const res = await fetch(`${ADMIN_BASE}/${bookingId}/status?status=${status}`, {
    method: 'PATCH',
  })
  if (!res.ok) throw new Error(await readError(res, 'อัปเดตสถานะไม่สำเร็จ'))
  return res.json()
}

export async function assignBooking(
  bookingId: number,
  staffId: number | null,
): Promise<Booking> {
  const res = await fetch(`${ADMIN_BASE}/${bookingId}/assignment`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ assigned_staff_id: staffId }),
  })
  if (!res.ok) throw new Error(await readError(res, 'มอบหมายคิวไม่สำเร็จ'))
  return res.json()
}

export interface StaffDirectoryEntry {
  id: number
  display_name: string
}

function isStaffDirectoryEntry(value: unknown): value is StaffDirectoryEntry {
  if (typeof value !== 'object' || value === null) return false
  const entry = value as Record<string, unknown>
  return typeof entry.id === 'number' && typeof entry.display_name === 'string'
}

export async function fetchStaffDirectory(): Promise<StaffDirectoryEntry[]> {
  const res = await fetch(`${API_BASE}/admin/users/workload`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดรายชื่อเจ้าหน้าที่ได้'))
  const body: unknown = await res.json()
  if (!Array.isArray(body)) throw new Error('ไม่สามารถโหลดรายชื่อเจ้าหน้าที่ได้')
  return body.filter(isStaffDirectoryEntry)
}

export async function resendBookingReminder(
  bookingId: number,
  options?: { confirmUncertain?: boolean },
): Promise<Booking> {
  const suffix = options?.confirmUncertain ? '?confirm_uncertain=true' : ''
  const res = await fetch(`${ADMIN_BASE}/${bookingId}/remind${suffix}`, {
    method: 'POST',
  })
  if (!res.ok) throw new BookingApiError(await readError(res, 'ส่งเตือนซ้ำไม่สำเร็จ'), res.status)
  return res.json()
}

export async function createWalkinBooking(payload: {
  service_type: string
  service_topic?: string | null
  booking_date: string
  booking_time: string
  contact_name?: string | null
  phone_number?: string | null
  note?: string | null
  email?: string | null
  idempotency_key?: string | null
}): Promise<Booking> {
  const res = await fetch(ADMIN_BASE, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error(await readError(res, 'เพิ่มคิวนอกไม่สำเร็จ'))
  return res.json()
}

export async function updateAdminBookingContact(
  bookingId: number,
  payload: {
    contact_name?: string | null
    phone_number?: string | null
    note?: string | null
    email?: string | null
  },
): Promise<Booking> {
  const res = await fetch(`${ADMIN_BASE}/${bookingId}/contact`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error(await readError(res, 'แก้ไขข้อมูลไม่สำเร็จ'))
  return res.json()
}

export async function fetchAdminAvailability(
  serviceType: string,
  date: string,
): Promise<Availability> {
  const query = new URLSearchParams({ service_type: serviceType, date })
  const res = await fetch(`${ADMIN_BASE}/availability?${query}`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดช่วงเวลาที่ว่างได้'))
  return res.json()
}

export async function fetchBookingSettings(): Promise<BookingSettings> {
  const res = await fetch(`${ADMIN_BASE}/settings`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดการตั้งค่าได้'))
  return res.json()
}

export interface BookingViewerSettings {
  service_types: string[]
  calendar_enabled: boolean
  email_enabled: boolean
}

export async function fetchBookingViewerSettings(): Promise<BookingViewerSettings> {
  const res = await fetch(`${ADMIN_BASE}/settings`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถโหลดการตั้งค่าได้'))
  return res.json()
}

export interface LineQuota {
  quota: number | null
  consumption: number
  remaining: number | null
}

export async function fetchLineQuota(): Promise<LineQuota> {
  const res = await fetch(`${ADMIN_BASE}/line-quota`)
  if (!res.ok) throw new Error(await readError(res, 'ไม่สามารถอ่านโควต้า LINE ได้'))
  return res.json()
}

export function describeQuota(quota: LineQuota | null): string {
  if (!quota) return ''
  if (quota.quota == null || quota.remaining == null) return 'โควต้า LINE: ไม่จำกัด'
  return `โควต้า LINE คงเหลือ ${quota.remaining} / ${quota.quota}`
}

export async function saveBookingSettings(settings: BookingSettings): Promise<BookingSettings> {
  const res = await fetch(`${ADMIN_BASE}/settings`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  })
  if (!res.ok) throw new Error(await readError(res, 'บันทึกการตั้งค่าไม่สำเร็จ'))
  return res.json()
}
