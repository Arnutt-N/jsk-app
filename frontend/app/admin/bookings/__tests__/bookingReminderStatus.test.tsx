// @vitest-environment jsdom
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AdminBookingsPage from '../page'
import { describeReminderStatus, type Booking } from '@/lib/booking'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'ADMIN' } }),
}))

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function makeBooking(overrides: Partial<Booking> = {}): Booking {
  return {
    id: 10,
    service_type: 'ปรึกษากฎหมาย',
    booking_date: '2026-12-01',
    booking_time: '09:30:00',
    queue_number: '261201-001',
    status: 'CONFIRMED',
    contact_name: 'สมชาย ใจดี',
    phone_number: '0812345678',
    note: null,
    reminder_sent_at: null,
    reminder_failed_at: null,
    reminder_latest_outcome: null,
    reminder_latest_at: null,
    reminder_email_outcome: null,
    reminder_email_sent_at: null,
    reminder_line_outcome: null,
    reminder_line_sent_at: null,
    assigned_staff_id: null,
    email: 'citizen@example.com',
    ...overrides,
  }
}

const SETTINGS = {
  enabled: true,
  service_types: ['ปรึกษากฎหมาย'],
  slot_minutes: 30,
  slot_capacity: 3,
  advance_days: 14,
  blackout_dates: [],
  reminder_enabled: true,
  reminder_lead_value: 1,
  reminder_lead_unit: 'DAY',
  walkin_enabled: true,
  calendar_enabled: true,
  resend_enabled: true,
  email_enabled: true,
  line_enabled: true,
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('describeReminderStatus', () => {
  it('distinguishes a refused resend after an earlier confirmed send', () => {
    const view = describeReminderStatus(
      makeBooking({
        reminder_sent_at: '2026-11-28T08:00:00Z',
        reminder_failed_at: '2026-11-29T09:00:00Z',
        reminder_latest_outcome: 'NOT_SENT',
        reminder_latest_at: '2026-11-29T09:00:00Z',
        reminder_email_outcome: 'SENT',
        reminder_line_outcome: 'NOT_SENT',
      }),
    )

    expect(view.state).toBe('NOT_SENT')
    expect(view.primaryText).toContain('ส่งเตือนซ้ำไม่สำเร็จ')
    expect(view.primaryText).not.toContain('ผลการส่งไม่แน่นอน')
    expect(view.priorConfirmedText).toContain('เตือนสำเร็จก่อนหน้า')
    expect(view.channelSummary).toBe('อีเมล: สำเร็จ / LINE: ไม่สำเร็จ')
  })

  it('shows uncertain latest outcome separately from earlier confirmed send', () => {
    const view = describeReminderStatus(
      makeBooking({
        reminder_sent_at: '2026-11-28T08:00:00Z',
        reminder_failed_at: '2026-11-29T09:00:00Z',
        reminder_latest_outcome: 'UNKNOWN',
        reminder_latest_at: '2026-11-29T09:00:00Z',
        reminder_email_outcome: 'SENT',
        reminder_line_outcome: 'UNKNOWN',
      }),
    )

    expect(view.state).toBe('UNKNOWN')
    expect(view.primaryText).toContain('ผลการส่งไม่แน่นอน')
    expect(view.priorConfirmedText).toContain('เตือนสำเร็จก่อนหน้า')
    expect(view.channelSummary).toBe('อีเมล: สำเร็จ / LINE: ไม่แน่นอน')
  })

  it('shows confirmed outcome cleanly without redundant channel noise when both match', () => {
    const view = describeReminderStatus(
      makeBooking({
        reminder_sent_at: '2026-11-29T09:00:00Z',
        reminder_latest_outcome: 'SENT',
        reminder_latest_at: '2026-11-29T09:00:00Z',
        reminder_email_outcome: 'SENT',
        reminder_line_outcome: 'SENT',
      }),
    )

    expect(view.state).toBe('SENT')
    expect(view.primaryText).toContain('เตือนแล้ว')
    expect(view.priorConfirmedText).toBeNull()
    expect(view.channelSummary).toBeNull()
  })
})

describe('AdminBookingsPage reminder outcome and 409 confirm flow', () => {
  it('renders refused resend status, prior success, and channel summary in the list', async () => {
    const row = makeBooking({
      reminder_sent_at: '2026-11-28T08:00:00Z',
      reminder_failed_at: '2026-11-29T09:00:00Z',
      reminder_latest_outcome: 'NOT_SENT',
      reminder_latest_at: '2026-11-29T09:00:00Z',
      reminder_email_outcome: 'SENT',
      reminder_line_outcome: 'NOT_SENT',
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (String(url).endsWith('/settings')) return jsonResponse(SETTINGS)
        return jsonResponse([row])
      }),
    )

    render(<AdminBookingsPage />)
    await screen.findByRole('list')

    expect(screen.getByText(/ส่งเตือนซ้ำไม่สำเร็จ/)).toBeInTheDocument()
    expect(screen.getByText(/เตือนสำเร็จก่อนหน้า/)).toBeInTheDocument()
    expect(screen.getByText('อีเมล: สำเร็จ / LINE: ไม่สำเร็จ')).toBeInTheDocument()
    expect(screen.queryByText(/ผลการส่งไม่แน่นอน/)).not.toBeInTheDocument()
  })

  it('prompts for explicit confirmation when 409 reports uncertain prior outcome and retries with confirm_uncertain=true', async () => {
    const user = userEvent.setup()
    const initialRow = makeBooking({
      reminder_sent_at: '2026-11-28T08:00:00Z',
      reminder_failed_at: '2026-11-28T08:00:00Z',
      reminder_latest_outcome: 'UNKNOWN',
      reminder_latest_at: '2026-11-28T08:00:00Z',
    })
    const updatedRow = makeBooking({
      reminder_sent_at: '2026-11-29T10:00:00Z',
      reminder_failed_at: null,
      reminder_latest_outcome: 'SENT',
      reminder_latest_at: '2026-11-29T10:00:00Z',
      reminder_line_outcome: 'SENT',
    })

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url)
      if (target.endsWith('/settings')) return jsonResponse(SETTINGS)
      if (target.includes('/remind') && init?.method === 'POST') {
        if (target.includes('confirm_uncertain=true')) {
          return jsonResponse(updatedRow, 200)
        }
        return jsonResponse(
          {
            detail:
              'ผลส่งเตือนก่อนหน้ายังไม่ชัดเจน (อีเมลค้างตรวจ หรือข้อความ LINE เกิน 23 ชม. 55 นาทีแล้ว) หากยืนยันส่งใหม่ กรุณากดยืนยันอีกครั้ง',
          },
          409,
        )
      }
      return jsonResponse([initialRow])
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<AdminBookingsPage />)
    await screen.findByRole('list')

    await user.click(screen.getByRole('button', { name: 'ส่งเตือนซ้ำคิว 261201-001' }))
    const firstDialog = await screen.findByRole('dialog')
    await user.click(within(firstDialog).getByRole('button', { name: 'ส่งเตือน' }))

    const confirmDialog = await screen.findByRole('dialog', { name: 'ยืนยันการส่งเตือนซ้ำ' })
    expect(within(confirmDialog).getByText(/ยังไม่ชัดเจน/)).toBeInTheDocument()
    await user.click(within(confirmDialog).getByRole('button', { name: 'ยืนยันส่งซ้ำ' }))

    await waitFor(() => {
      const remindUrls = fetchMock.mock.calls
        .map(([u, i]) => ({ url: String(u), method: (i as RequestInit | undefined)?.method }))
        .filter((entry) => entry.url.includes('/remind') && entry.method === 'POST')
        .map((entry) => entry.url)
      expect(remindUrls).toHaveLength(2)
      expect(remindUrls[1]).toContain('confirm_uncertain=true')
    })

    await waitFor(() => expect(screen.getByText(/เตือนแล้ว/)).toBeInTheDocument())
  })
})
