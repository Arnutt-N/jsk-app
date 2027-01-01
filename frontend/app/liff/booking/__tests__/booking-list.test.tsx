// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { toISODate, type Booking } from '@/lib/booking'
import { EMPTY_DRAFT, saveDraft } from '@/lib/booking/draft'
import { SESSION_EXPIRED_MESSAGE } from '@/lib/liff/session-expired'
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
  /** Every route checks the same token, so an expired one fails them all. */
  expired?: boolean
  myFailOnce?: boolean
  meHang?: Promise<Response>
  /** Staff got there first: the queue is gone and the cancel is refused. */
  cancelRefused?: boolean
  /** Answers to the first booking requests, in order. Later ones succeed. */
  bookReplies?: (() => Promise<Response>)[]
}

function installMock(config: MockConfig) {
  let meCalls = 0
  const meBodies: Booking[][] = []
  const queue = [...(config.myBookings ?? [])]

  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input)
    if (url.endsWith('/me')) meCalls += 1
    if (config.expired) return jsonResponse({ detail: 'Invalid LIFF ID token' }, 401)
    if (url.endsWith('/me')) {
      if (config.meHang && meCalls === 1) return config.meHang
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
      if (config.cancelRefused) return jsonResponse({ detail: 'การจองนี้ยกเลิกไม่ได้แล้ว' }, 409)
      return jsonResponse(target ?? makeBooking(id, { status: 'CANCELLED' }))
    }
    if (init?.method === 'POST' && url.endsWith('/liff/bookings')) {
      const reply = config.bookReplies?.shift()
      if (reply) return reply()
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

function renderPage() {
  return render(
    <ToastProvider>
      <LiffBookingPage />
    </ToastProvider>,
  )
}

/** Reopen the page where the citizen left it: a slot puts them on the contact step. */
function seedDraft(slotId: string | null) {
  saveDraft({
    ...EMPTY_DRAFT,
    service: 'ปรึกษากฎหมาย',
    topic: 'แพ่ง',
    date: futureDate(1),
    slotId,
    prefix: 'นาย',
    firstname: 'สมชาย',
    lastname: 'ใจดี',
    phoneNumber: '0812345678',
  })
}

const queueList = () => screen.findByRole('list', { name: 'คิวล่วงหน้าของฉัน' })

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

    renderPage()

    const list = await queueList()
    const items = within(list).getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0]).toHaveTextContent('LIFF-1')
    expect(items[1]).toHaveTextContent('CHAT-1')
  })

  it('shows loading, then empty, and opens the form only after the answer', async () => {
    let resolveMe!: (r: Response) => void
    const hanging = new Promise<Response>((res) => {
      resolveMe = res
    })
    installMock({ meHang: hanging })
    renderPage()

    await screen.findByText('กำลังโหลดคิวของคุณ...')
    // Nobody may start filling in a form that the answer could take away again.
    expect(screen.queryByRole('button', { name: 'ถัดไป' })).not.toBeInTheDocument()
    await act(async () => {
      resolveMe(jsonResponse([]))
    })
    expect(await screen.findByText('คุณยังไม่มีคิวล่วงหน้า')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'ถัดไป' })).toBeEnabled()
  })

  it('loads again from the retry button, and keeps the form open meanwhile', async () => {
    const { getMeCalls } = installMock({ myFailOnce: true, myBookings: [makeBooking(7)] })
    renderPage()

    await screen.findByText(/โหลดคิวของคุณไม่สำเร็จ/)
    expect(screen.getByRole('button', { name: 'ถัดไป' })).toBeEnabled()
    await userEvent.click(screen.getByRole('button', { name: 'ลองโหลดคิวอีกครั้ง' }))

    expect(await screen.findByText('Q-7')).toBeInTheDocument()
    expect(getMeCalls()).toBe(2)
  })

  it('loads again when the citizen comes back to the page after a failed load', async () => {
    const { getMeCalls } = installMock({ myFailOnce: true, myBookings: [makeBooking(7)] })
    renderPage()

    expect(await screen.findByText(/โหลดคิวของคุณไม่สำเร็จ/)).toBeInTheDocument()
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))

    expect(await screen.findByText('Q-7')).toBeInTheDocument()
    expect(getMeCalls()).toBe(2)
  })

  it('closes the page on an expired session, because asking again sends the same token', async () => {
    const { getMeCalls } = installMock({ expired: true })
    renderPage()

    await screen.findByText(SESSION_EXPIRED_MESSAGE)
    expect(screen.queryByText('Invalid LIFF ID token')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'ถัดไป' })).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'ปิดหน้าต่าง' }))

    expect(window.liff!.closeWindow).toHaveBeenCalled()
    expect(getMeCalls()).toBe(1)
  })

  it('explains an expired session that only shows up when the booking is confirmed', async () => {
    seedDraft('09:30:00')
    const config: MockConfig = {}
    installMock(config)
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    config.expired = true
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันการจอง' }))

    expect(await screen.findByText(SESSION_EXPIRED_MESSAGE)).toBeInTheDocument()
    expect(screen.queryByText('Invalid LIFF ID token')).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'เลือกวันที่' })).not.toBeInTheDocument()
  })

  it('keeps a failed-load warning above the form while the citizen is filling it in', async () => {
    seedDraft('09:30:00')
    installMock({ myFailOnce: true })
    renderPage()

    const warning = await screen.findByText(/โหลดคิวของคุณไม่สำเร็จ/)
    const next = screen.getByRole('button', { name: 'ถัดไป' })
    expect(warning.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('shows only the connection error when LINE cannot start', async () => {
    installMock({})
    vi.mocked(window.liff!.init).mockRejectedValue(new Error('init failed'))
    renderPage()

    await screen.findByText(/ไม่สามารถเชื่อมต่อ LINE ได้/)
    expect(screen.queryByText('กำลังโหลดคิวของคุณ...')).not.toBeInTheDocument()
  })

  it('keeps the newest list when an older answer arrives late', async () => {
    const { fn } = installMock({})
    const answers: Array<(r: Response) => void> = []
    const other = fn.getMockImplementation()!
    fn.mockImplementation((input, init) =>
      String(input).endsWith('/me') ? new Promise<Response>((res) => answers.push(res)) : other(input, init),
    )
    renderPage()
    await waitFor(() => expect(answers).toHaveLength(1))
    document.dispatchEvent(new Event('visibilitychange'))
    await waitFor(() => expect(answers).toHaveLength(2))

    await act(async () => answers[1](jsonResponse([makeBooking(2)])))
    await act(async () => answers[0](jsonResponse([makeBooking(1)])))

    expect(screen.getByText('Q-2')).toBeInTheDocument()
    expect(screen.queryByText('Q-1')).not.toBeInTheDocument()
  })
})

describe('three-queue cap before entry', () => {
  it('at three active future queues blocks form entry, shows the list and staff contact', async () => {
    installMock({
      myBookings: [makeBooking(1), makeBooking(2), makeBooking(3)],
      maxCap: 3,
    })
    renderPage()

    const alerts = await screen.findAllByRole('alert')
    const capAlert = alerts.find((el) => el.textContent?.includes('3 คิว'))
    expect(capAlert).toBeTruthy()
    expect(capAlert!).toHaveTextContent(/ติดต่อเจ้าหน้าที่/)
    expect(await queueList()).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'ถัดไป' })).not.toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'ขั้นตอนการจอง' })).not.toBeInTheDocument()
  })

  it.each([
    ['date', null],
    ['contact', '09:30:00'],
  ])('shows no form at the cap when the saved draft stops at the %s step', async (_step, slotId) => {
    seedDraft(slotId)
    installMock({ myBookings: [makeBooking(1), makeBooking(2), makeBooking(3)] })
    renderPage()

    await queueList()
    expect(screen.queryByRole('button', { name: 'ถัดไป' })).not.toBeInTheDocument()
    expect(screen.queryByPlaceholderText('ชื่อจริง')).not.toBeInTheDocument()
  })

  it('shows no form when the page is opened again after booking the third queue', async () => {
    seedDraft('09:30:00')
    installMock({ myBookings: [makeBooking(1), makeBooking(2)] })
    const firstVisit = renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันการจอง' }))
    await screen.findByText('จองคิวสำเร็จ')
    firstVisit.unmount()
    renderPage()

    await queueList()
    expect(screen.queryByPlaceholderText('ชื่อจริง')).not.toBeInTheDocument()
  })

  it('lets two active queues proceed, with the steps on show', async () => {
    installMock({ myBookings: [makeBooking(1), makeBooking(2)], maxCap: 3 })
    renderPage()
    expect(await screen.findByRole('button', { name: 'ถัดไป' })).toBeEnabled()
    expect(screen.getByRole('list', { name: 'ขั้นตอนการจอง' })).toBeInTheDocument()
  })

  it.each([
    ['above the form on the first step', null, Node.DOCUMENT_POSITION_FOLLOWING],
    ['below the form once the citizen is filling it in', '09:30:00', Node.DOCUMENT_POSITION_PRECEDING],
  ])('puts the list %s', async (_where, slotId, formIs) => {
    if (slotId) seedDraft(slotId)
    installMock({ myBookings: [makeBooking(1), makeBooking(2)] })
    renderPage()

    const list = await queueList()
    const next = screen.getByRole('button', { name: 'ถัดไป' })
    expect(list.compareDocumentPosition(next) & formIs).toBeTruthy()
  })

  it('updates the list and shows why when staff already cancelled that queue', async () => {
    installMock({ myBookings: [makeBooking(1), makeBooking(2)], cancelRefused: true })
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'ยกเลิกคิว Q-1' }))
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันยกเลิก' }))

    expect(await screen.findByText('การจองนี้ยกเลิกไม่ได้แล้ว')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByText('Q-1')).not.toBeInTheDocument())
    expect(screen.queryByRole('button', { name: 'ยืนยันยกเลิก' })).not.toBeInTheDocument()
  })

  it('refreshes the list after cancelling and allows booking again', async () => {
    installMock({ myBookings: [makeBooking(1), makeBooking(2), makeBooking(3)] })
    renderPage()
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
    renderPage()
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

describe('a booking whose reply was lost', () => {
  const lost = async (): Promise<Response> => {
    throw new TypeError('Failed to fetch')
  }
  const savedEarlier = (booking: Booking) => async () =>
    jsonResponse({ detail: { code: 'BOOKING_ALREADY_SAVED', message: 'saved', booking } }, 409)

  /** Opens the review and confirms. Returns the keys sent so far. */
  async function confirmOnce(bookReplies: MockConfig['bookReplies']) {
    seedDraft('09:30:00')
    const { fn } = installMock({ bookReplies })
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันการจอง' }))
    return () =>
      fn.mock.calls
        .filter(([url, init]) => String(url).endsWith('/liff/bookings') && init?.method === 'POST')
        .map(([, init]) => JSON.parse(String(init?.body)).idempotency_key as string)
  }

  it.each([
    ['the connection drops', lost],
    ['a gateway answers with a page', async () => new Response('<html>504</html>', { status: 504 })],
    ['the server fails after saving', async () => jsonResponse({ detail: 'Internal Server Error' }, 500)],
  ])('keeps the review and the same key when %s', async (_name, reply) => {
    const keys = await confirmOnce([reply])

    expect(await screen.findByText(/ยังไม่ทราบว่าจองสำเร็จหรือไม่/)).toBeInTheDocument()
    expect(screen.queryByText('Failed to fetch')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'ยืนยันการจอง' }))

    expect(await screen.findByText('หมายเลขคิวของท่าน')).toBeInTheDocument()
    expect(screen.queryByText(/ยังไม่ทราบว่าจองสำเร็จหรือไม่/)).not.toBeInTheDocument()
    expect(keys()).toHaveLength(2)
    expect(keys()[0]).toBeTruthy()
    expect(keys()[1]).toBe(keys()[0])
  })

  it.each([
    [429, 'Too many requests, please try again later', /ส่งคำขอบ่อยเกินไป/],
    [502, 'ยืนยันตัวตนกับ LINE ไม่สำเร็จ กรุณาลองใหม่', /ยืนยันตัวตนกับ LINE ไม่สำเร็จ/],
  ])('stays on the review with the reason when a retry gets a %i', async (status, detail, shown) => {
    const keys = await confirmOnce([lost, async () => jsonResponse({ detail }, status)])
    await screen.findByText(/ยังไม่ทราบว่าจองสำเร็จหรือไม่/)
    await userEvent.click(screen.getByRole('button', { name: 'ยืนยันการจอง' }))

    expect(await screen.findByText(shown)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'ยืนยันการจอง' }))
    expect(await screen.findByText('หมายเลขคิวของท่าน')).toBeInTheDocument()
    expect(new Set(keys()).size).toBe(1)
  })

  it('says why when the chosen time is taken and asks for another one', async () => {
    await confirmOnce([async () => jsonResponse({ detail: 'ช่วงเวลานี้เต็มแล้ว กรุณาเลือกเวลาอื่น' }, 409)])

    expect(await screen.findByRole('heading', { name: 'เลือกวันที่' })).toBeInTheDocument()
    expect(await screen.findByText('ช่วงเวลานี้เต็มแล้ว กรุณาเลือกเวลาอื่น')).toBeInTheDocument()
  })

  it('still sends the same key after the page is closed and opened again', async () => {
    const keys = await confirmOnce([lost])
    await screen.findByText(/ยังไม่ทราบว่าจองสำเร็จหรือไม่/)
    cleanup()
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'ถัดไป' }))
    await userEvent.click(await screen.findByRole('button', { name: 'ยืนยันการจอง' }))

    expect(await screen.findByText('หมายเลขคิวของท่าน')).toBeInTheDocument()
    expect(keys()).toHaveLength(2)
    expect(keys()[1]).toBe(keys()[0])
  })

  it('shows the queue saved earlier when the details have changed since', async () => {
    await confirmOnce([savedEarlier(makeBooking(7, { queue_number: 'Q-SAVED', booking_time: '13:00:00' }))])

    expect(await screen.findByText('Q-SAVED')).toBeInTheDocument()
    expect(screen.getByText('13:00 น.')).toBeInTheDocument()
    expect(screen.getByText(/ท่านจองคิวนี้ไว้ก่อนแล้ว/)).toBeInTheDocument()
  })

  it('says the earlier queue was cancelled and books again under a new key', async () => {
    const keys = await confirmOnce([savedEarlier(makeBooking(7, { status: 'CANCELLED' }))])

    expect(await screen.findByText(/คิวที่จองก่อนหน้านี้ถูกยกเลิก/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'ยืนยันการจอง' }))

    expect(await screen.findByText('หมายเลขคิวของท่าน')).toBeInTheDocument()
    expect(keys()[1]).not.toBe(keys()[0])
  })
})
