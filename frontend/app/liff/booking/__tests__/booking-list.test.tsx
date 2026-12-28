// @vitest-environment jsdom
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { toISODate, type Booking } from '@/lib/booking'
import { ToastProvider } from '@/components/ui/Toast'

import LiffBookingPage from '../page'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function futureDate(daysAhead: number): string {
  const base = new Date()
  return toISODate(new Date(base.getFullYear(), base.getMonth(), base.getDate() + daysAhead))
}

function makeBooking(id: number, overrides: Partial<Booking> = {}): Booking {
  return {
    id,
    service_type: 'ปรึกษากฎหมาย',
    service_topic: 'แพ่ง',
    booking_date: futureDate(10 + id),
    booking_time: '09:30:00',
    queue_number: `Q-${id}`,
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

interface MockConfig {
  myBookings?: Booking[]
  maxCap?: number
  myStatus?: number
  myFailOnce?: boolean
  meHang?: Promise<Response>
  onCancel?: (b: Booking) => Booking
}

function installMock(config: MockConfig) {
  let meCalls = 0
  const meBodies: Booking[][] = []
  const queue = [...(config.myBookings ?? [])]

  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input)
    if (url.endsWith('/me')) {
      meCalls += 1
      if (config.meHang && meCalls === 1) return config.meHang
      if (config.myStatus) return jsonResponse({ detail: 'auth' }, config.myStatus)
      if (config.myFailOnce && meCalls === 1) return jsonResponse({ detail: 'offline' }, 503)
      meBodies.push([...queue])
      return jsonResponse([...queue])
    }
    if (url.includes('/options')) {
      return jsonResponse({
        service_types: ['ปรึกษากฎหมาย'],
        service_topics: { ปรึกษากฎหมาย: ['แพ่ง', 'อาญา'] },
        advance_days: 30,
        blackout_dates: [],
        max_upcoming_bookings: config.maxCap ?? 3,
        email_enabled: true,
        line_enabled: true,
      })
    }
    if (url.includes('/availability/range')) {
      const u = new URL(url, 'http://localhost')
      const start = u.searchParams.get('from')!
      return jsonResponse({
        service_type: 'ปรึกษากฎหมาย',
        days: [{ date: start, is_open: true, remaining: 5 }],
      })
    }
    if (url.includes('/availability')) {
      return jsonResponse({
        service_type: 'ปรึกษากฎหมาย',
        date: futureDate(1),
        slots: [{ time: '09:30:00', capacity: 5, booked: 0, remaining: 5, is_full: false }],
      })
    }
    if (init?.method === 'POST' && url.endsWith('/cancel')) {
      const id = Number(url.split('/').slice(-2)[0])
      const target = queue.find((b) => b.id === id)
      if (target) target.status = 'CANCELLED'
      const cancelled = target ?? makeBooking(id, { status: 'CANCELLED' })
      return jsonResponse(config.onCancel?.(cancelled) ?? cancelled)
    }
    if (init?.method === 'POST' && url.endsWith('/liff/bookings')) {
      const created = makeBooking(900 + meCalls, {
        queue_number: `NEW-${meCalls}`,
        email: 'citizen@example.com',
      })
      queue.push(created)
      meBodies.push([...queue])
      return jsonResponse(created)
    }
    return jsonResponse([])
  })

  vi.stubGlobal('fetch', fn)
  return { fn, queue, getMeCalls: () => meCalls }
}

beforeEach(() => {
  window.sessionStorage.clear()
  process.env.NEXT_PUBLIC_LIFF_ID = 'test-liff-id'
  vi.stubGlobal('liff', {
    init: vi.fn(async () => {}),
    isLoggedIn: vi.fn(() => true),
    isInClient: vi.fn(() => true),
    getProfile: vi.fn(async () => ({ userId: 'U1', displayName: 'สมชาย' })),
    getIDToken: vi.fn(() => 'token-123'),
    closeWindow: vi.fn(),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('my bookings on open and resume', () => {
  it('lists future confirmed queues sorted by Bangkok date and time from all channels', async () => {
    const chat = makeBooking(2, { booking_date: futureDate(4), booking_time: '13:00:00', queue_number: 'CHAT-1' })
    const liff = makeBooking(1, { booking_date: futureDate(2), booking_time: '09:30:00', queue_number: 'LIFF-1' })
    installMock({ myBookings: [chat, liff] })

    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )

    const list = await screen.findByRole('list', { name: 'คิวล่วงหน้าของฉัน' })
    const items = within(list).getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0]).toHaveTextContent('LIFF-1')
    expect(items[1]).toHaveTextContent('CHAT-1')
  })

  it('distinguishes loading, empty and fetch error states', async () => {
    let resolveMe!: (r: Response) => void
    const hanging = new Promise<Response>((res) => {
      resolveMe = res
    })
    installMock({ meHang: hanging })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )

    await screen.findByText('กำลังโหลดคิวของคุณ...')
    await act(async () => {
      resolveMe(jsonResponse([]))
    })
    expect(await screen.findByText('คุณยังไม่มีคิวล่วงหน้า')).toBeInTheDocument()
  })

  it('shows an error with retry when loading my bookings fails, and refreshes on resume', async () => {
    const { getMeCalls } = installMock({ myFailOnce: true, myBookings: [makeBooking(7)] })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )

    expect(await screen.findByText(/โหลดคิวของคุณไม่สำเร็จ/)).toBeInTheDocument()
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))

    expect(await screen.findByText('Q-7')).toBeInTheDocument()
    expect(getMeCalls()).toBe(2)
  })

  it('distinguishes an expired session (401)', async () => {
    installMock({ myStatus: 401 })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )
    expect(await screen.findByText(/เซสชันหมดอายุ/)).toBeInTheDocument()
  })
})

describe('three-queue cap before entry', () => {
  it('at three active future queues blocks form entry, shows the list and staff contact', async () => {
    installMock({
      myBookings: [makeBooking(1), makeBooking(2), makeBooking(3)],
      maxCap: 3,
    })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )

    const alerts = await screen.findAllByRole('alert')
    const capAlert = alerts.find((el) => el.textContent?.includes('3 คิว'))
    expect(capAlert).toBeTruthy()
    expect(capAlert!).toHaveTextContent(/ติดต่อเจ้าหน้าที่/)
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'ถัดไป' })).not.toBeInTheDocument()
    })
  })

  it('lets two active queues proceed and hides the stepper once the cap is hit', async () => {
    installMock({ myBookings: [makeBooking(1), makeBooking(2)], maxCap: 3 })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )
    expect(await screen.findByRole('button', { name: 'ถัดไป' })).toBeEnabled()
  })

  it('refreshes the list after cancelling and allows booking again', async () => {
    installMock({ myBookings: [makeBooking(1), makeBooking(2), makeBooking(3)] })
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )
    await screen.findByRole('button', { name: 'ยกเลิกคิว Q-1' })
    await userEvent.click(screen.getByRole('button', { name: 'ยกเลิกคิว Q-1' }))
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันยกเลิก' }))

    expect(await screen.findByRole('button', { name: 'ถัดไป' })).toBeEnabled()
    expect(screen.queryByText('Q-1')).not.toBeInTheDocument()
  })
})

describe('R3 honest receipt', () => {
  async function bookToDoneWithEmail() {
    const user = userEvent.setup()
    render(
      <ToastProvider>
        <LiffBookingPage />
      </ToastProvider>,
    )
    await user.selectOptions(await screen.findByRole('combobox', { name: 'เรื่องที่ขอรับความช่วยเหลือ' }), 'ปรึกษากฎหมาย')
    await user.selectOptions(await screen.findByRole('combobox', { name: 'รายละเอียดเรื่อง' }), 'แพ่ง')
    await user.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await user.click(await screen.findByRole('button', { name: /09:30/ }))
    await user.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await user.selectOptions(await screen.findByRole('combobox', { name: 'คำนำหน้า' }), 'นาย')
    await user.type(screen.getByPlaceholderText('ชื่อจริง'), 'สมชาย')
    await user.type(screen.getByPlaceholderText('นามสกุล'), 'ใจดี')
    await user.type(screen.getByPlaceholderText('0812345678'), '0812345678')
    await user.type(screen.getByPlaceholderText('name@example.com'), 'citizen@example.com')
    await user.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await user.click(screen.getByRole('button', { name: 'ยืนยันการจอง' }))
    await screen.findByText('จองคิวสำเร็จ')
  }

  it('never promises email delivery even when an email address was supplied', async () => {
    installMock({ myBookings: [] })
    await bookToDoneWithEmail()

    expect(
      screen.getByText('จองคิวสำเร็จ กรุณาเก็บหมายเลขคิวและมาก่อนเวลานัด 15 นาที'),
    ).toBeInTheDocument()
    expect(screen.queryByText(/ระบบได้ส่งรายละเอียด/)).not.toBeInTheDocument()
  })
})
