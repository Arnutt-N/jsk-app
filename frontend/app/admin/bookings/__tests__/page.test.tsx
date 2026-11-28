// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AdminBookingsPage from '../page'
import type { Booking } from '@/lib/booking'
import { isoToYMD } from '@/lib/utils'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'ADMIN' } }),
}))

vi.mock('@/components/ui/CalendarPickerTH', () => ({
  default: function MockCalendarPicker({
    value,
    onChange,
    ariaLabel,
  }: {
    value: string | null
    onChange: (val: string | null) => void
    ariaLabel?: string
  }) {
    return (
      <input
        type="date"
        aria-label={ariaLabel || 'วันที่'}
        value={value ? isoToYMD(value) : ''}
        onChange={(e) => {
          const val = e.target.value
          if (!val) {
            onChange(null)
          } else {
            const d = new Date(`${val}T00:00:00`)
            onChange(!isNaN(d.getTime()) ? d.toISOString() : null)
          }
        }}
      />
    )
  },
}))

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function booking(overrides: Partial<Booking> = {}): Booking {
  return {
    id: 10,
    service_type: 'ปรึกษากฎหมาย',
    booking_date: '2026-08-19',
    booking_time: '09:30:00',
    queue_number: '260819-001',
    status: 'CONFIRMED',
    contact_name: 'สมชาย ใจดี',
    phone_number: '0812345678',
    note: null,
    reminder_sent_at: null,
    assigned_staff_id: null,
    email: null,
    ...overrides,
  }
}

let fetchMock: ReturnType<typeof vi.fn>

function mockFetch(list: Booking[], settings: unknown = {}) {
  fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (String(url).includes('/settings')) return jsonResponse(settings)
    if (init?.method === 'PATCH') {
      const status = new URL(url, 'http://test').searchParams.get('status')
      return jsonResponse(booking({ status: status as Booking['status'] }))
    }
    return jsonResponse(list)
  })
  vi.stubGlobal('fetch', fetchMock)
}

async function renderLoaded(list: Booking[] = [booking()], settings: unknown = {}) {
  mockFetch(list, settings)
  render(<AdminBookingsPage />)
  await waitFor(() => expect(fetchMock).toHaveBeenCalled())
}

/**
 * Queries scoped to the booking list.
 *
 * The status filter renders an <option> for every status, so an unscoped
 * `getByText('มาตามนัดแล้ว')` matches the dropdown as well as the badge.
 */
async function list() {
  return within(await screen.findByRole('list'))
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('the day list', () => {
  it('shows the queue number, time and contact for each booking', async () => {
    await renderLoaded()
    const row = await list()
    expect(row.getByText('09:30')).toBeInTheDocument()
    expect(row.getByText('260819-001')).toBeInTheDocument()
    expect(row.getByText('สมชาย ใจดี')).toBeInTheDocument()
    expect(row.getByText('ยืนยันแล้ว')).toBeInTheDocument()
  })

  it('falls back to a placeholder when no name was given', async () => {
    await renderLoaded([booking({ contact_name: null })])
    expect((await list()).getByText('ไม่ระบุชื่อ')).toBeInTheDocument()
  })

  it('says so plainly when the selected day is empty', async () => {
    const user = userEvent.setup()
    await renderLoaded([])

    await user.type(screen.getByLabelText('จากวันที่'), '2026-08-19')
    await user.type(screen.getByLabelText('ถึงวันที่'), '2026-08-19')

    expect(await screen.findByText('ไม่มีการจองในช่วงวันที่เลือก')).toBeInTheDocument()
  })

  it('says "ไม่มีการจอง" when no date filter is set', async () => {
    await renderLoaded([])
    expect(await screen.findByText('ไม่มีการจอง')).toBeInTheDocument()
    expect(screen.queryByText('ไม่มีการจองในช่วงวันที่เลือก')).not.toBeInTheDocument()
  })

  it('renders the shared preset buttons and custom range inputs', async () => {
    await renderLoaded()
    for (const label of ['7 วัน', '30 วัน', '90 วัน', 'ปีนี้']) {
      expect(screen.getByRole('button', { name: label })).toBeInTheDocument();
    }
    expect(screen.getByLabelText('จากวันที่')).toBeInTheDocument();
    expect(screen.getByLabelText('ถึงวันที่')).toBeInTheDocument();
  })

  it('requests all days by default (no date param)', async () => {
    await renderLoaded()
    await waitFor(() => {
      const [url] = fetchMock.mock.calls[0]
      expect(String(url)).not.toContain('date=')
      expect(String(url)).not.toContain('start_date=')
    })
  })

  it('requests the selected range when custom dates are chosen', async () => {
    const user = userEvent.setup()
    await renderLoaded()

    await user.type(screen.getByLabelText('จากวันที่'), '2026-08-19')
    await user.type(screen.getByLabelText('ถึงวันที่'), '2026-08-21')

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([url]) => String(url).includes('start_date=2026-08-19') && String(url).includes('end_date=2026-08-21'),
      )
      expect(call).toBeTruthy()
    })
  })

  it('shows a Thai error and never fetches the reversed pair', async () => {
    const user = userEvent.setup()
    await renderLoaded()

    await user.type(screen.getByLabelText('จากวันที่'), '2026-08-21')
    await user.type(screen.getByLabelText('ถึงวันที่'), '2026-08-19')

    expect(await screen.findByText('วันที่เริ่มต้นต้องไม่มากกว่าวันที่สิ้นสุด')).toBeInTheDocument()
    // A lone start is a valid open-ended fetch; the reversed PAIR must never go out.
    const reversedCall = fetchMock.mock.calls.find(
      ([url]) => String(url).includes('start_date=2026-08-21') && String(url).includes('end_date=2026-08-19'),
    )
    expect(reversedCall).toBeUndefined()
  })

  it('says "ทุกวัน" in the footer when no date is selected', async () => {
    await renderLoaded()
    expect(await screen.findByText('แสดงรายการทุกวัน')).toBeInTheDocument()
  })

  it('clears date filter and re-fetches all bookings when "ล้างตัวกรอง" is clicked', async () => {
    const user = userEvent.setup()
    await renderLoaded()
    await user.type(screen.getByLabelText('จากวันที่'), '2026-08-19')
    await user.type(screen.getByLabelText('ถึงวันที่'), '2026-08-19')
    const clearButton = await screen.findByRole('button', { name: 'ล้างตัวกรอง' })
    await user.click(clearButton)
    await waitFor(() => {
      const lastCall = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
      expect(String(lastCall[0])).not.toContain('start_date=')
      expect(String(lastCall[0])).not.toContain('date=')
    })
  })
})

describe('notification channel badge', () => {
  it('shows the email channel when an address is on file', async () => {
    await renderLoaded([booking({ email: 'citizen@example.com' })], { email_enabled: true })
    expect((await list()).getByText('อีเมล')).toBeInTheDocument()
  })

  it('shows the LINE channel otherwise', async () => {
    await renderLoaded()
    expect((await list()).getByText('LINE')).toBeInTheDocument()
  })
})

describe('counter actions', () => {
  it('offers actions only for a confirmed booking', async () => {
    await renderLoaded([booking({ status: 'COMPLETED' })])
    const row = await list()
    expect(row.getByText('มาตามนัดแล้ว')).toBeInTheDocument()
    expect(row.queryByRole('button', { name: 'มาแล้ว' })).not.toBeInTheDocument()
  })

  it('sends the chosen status to the status endpoint', async () => {
    const user = userEvent.setup()
    await renderLoaded()

    await user.click(await screen.findByRole('button', { name: 'ไม่มา' }))

    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(([, init]) => init?.method === 'PATCH')
      expect(patch).toBeTruthy()
      expect(String(patch![0])).toBe('/api/v1/admin/bookings/10/status?status=NOSHOW')
    })
  })

  it('reflects the new status without a full reload', async () => {
    const user = userEvent.setup()
    await renderLoaded()

    await user.click(await screen.findByRole('button', { name: 'มาแล้ว' }))

    await waitFor(async () =>
      expect((await list()).getByText('มาตามนัดแล้ว')).toBeInTheDocument(),
    )
  })

  it('surfaces a failed update instead of silently reverting', async () => {
    const user = userEvent.setup()
    await renderLoaded()
    await screen.findByRole('button', { name: 'ยกเลิก' })

    fetchMock.mockImplementationOnce(async () =>
      jsonResponse({ detail: 'อัปเดตสถานะไม่สำเร็จ' }, 409),
    )
    await user.click(screen.getByRole('button', { name: 'ยกเลิก' }))

    expect(await screen.findByText('อัปเดตสถานะไม่สำเร็จ')).toBeInTheDocument()
  })
})

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

describe('latest-request ownership', () => {
  async function startTwoRequests() {
    const older = deferred<Response>()
    const newer = deferred<Response>()
    fetchMock = vi.fn((url: string) => {
      if (String(url).includes('/settings')) return Promise.resolve(jsonResponse({}))
      return String(url).includes('start_date=2026-09-01') ? newer.promise : older.promise
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<AdminBookingsPage />)

    const listCalls = () =>
      fetchMock.mock.calls.filter(([url]) => String(url).includes('/admin/bookings?'))
    await waitFor(() => expect(listCalls().length).toBe(1))

    // The shared filter only puts dates in the URL once both ends are set.
    fireEvent.change(screen.getByLabelText('จากวันที่'), { target: { value: '2026-09-01' } })
    fireEvent.change(screen.getByLabelText('ถึงวันที่'), { target: { value: '2026-09-02' } })
    await waitFor(() =>
      expect(listCalls().some(([url]) => String(url).includes('start_date=2026-09-01'))).toBe(true),
    )
    return { older, newer }
  }

  it('keeps the newest rows when an older successful response lands last', async () => {
    const { older, newer } = await startTwoRequests()

    await act(async () => {
      newer.resolve(jsonResponse([booking({ id: 2, contact_name: 'ลูกค้าใหม่' })]))
      await newer.promise
    })
    expect(await screen.findByText('ลูกค้าใหม่')).toBeInTheDocument()

    await act(async () => {
      older.resolve(jsonResponse([booking({ id: 1, contact_name: 'ลูกค้าเก่า' })]))
      await older.promise
    })
    expect(screen.queryByText('ลูกค้าเก่า')).not.toBeInTheDocument()
    expect(screen.getByText('ลูกค้าใหม่')).toBeInTheDocument()
  })

  it('ignores an older failure that lands after the newest success', async () => {
    const { older, newer } = await startTwoRequests()

    await act(async () => {
      newer.resolve(jsonResponse([booking({ id: 2, contact_name: 'ลูกค้าใหม่' })]))
      await newer.promise
    })
    expect(await screen.findByText('ลูกค้าใหม่')).toBeInTheDocument()

    await act(async () => {
      older.reject(new Error('network down'))
      await older.promise.catch(() => {})
    })
    expect(screen.queryByText('network down')).not.toBeInTheDocument()
    expect(screen.getByText('ลูกค้าใหม่')).toBeInTheDocument()
  })
})
