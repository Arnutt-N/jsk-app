// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import LiffDebtMediationPage from '../page'
import { SUBMIT_UNKNOWN_MESSAGE } from '@/lib/liff/submit-debt-mediation'

vi.setConfig({ testTimeout: 15_000 })
vi.mock('@/hooks/useLiffInit', () => ({
  useLiffInit: () => ({ idToken: 'tok', profile: null, isInLineApp: false, setIsInLineApp: vi.fn() }),
  getWindowLiff: () => undefined,
}))
vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }))

const SAVED = () => jsonResponse({ id: 9, status: 'PENDING' }, 201)
const CONFLICT = () =>
  jsonResponse({ detail: { code: 'SUBMISSION_PAYLOAD_CONFLICT', message: 'ข้อมูลไม่ตรงกับเดิม' } }, 409)
const submit = vi.fn<(init: RequestInit) => Promise<Response>>()

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function sent(call: number) {
  const init = submit.mock.calls[call][0]
  return { id: new Headers(init.headers).get('x-submission-id'), body: JSON.parse(String(init.body)) }
}

async function fillForm() {
  fireEvent.click(await screen.findByRole('button', { name: /^ลูกหนี้/ }))
  fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }))
  await screen.findByRole('option', { name: 'สกลนคร' })
  fireEvent.change(screen.getByLabelText(/คำนำหน้า/), { target: { value: 'นาย' } })
  fireEvent.change(screen.getByPlaceholderText('ระบุชื่อจริง'), { target: { value: 'สมชาย' } })
  fireEvent.change(screen.getByPlaceholderText('ระบุนามสกุล'), { target: { value: 'ใจดี' } })
  fireEvent.change(screen.getByPlaceholderText('0xx-xxx-xxxx'), { target: { value: '0812345678' } })
  fireEvent.change(screen.getByPlaceholderText('0.00'), { target: { value: '20000' } })
  fireEvent.change(screen.getByLabelText(/จังหวัดที่อาศัย/), { target: { value: 'สกลนคร' } })
  fireEvent.click(screen.getByRole('button', { name: /^หนี้นอกระบบ/ }))
  fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }))
  editCounterparty('นายทุน')
  fireEvent.change(screen.getByPlaceholderText('เช่น ร้อยละ 5 ต่อเดือน'), { target: { value: 'ร้อยละ 5' } })
  fireEvent.click(screen.getByRole('button', { name: 'รายได้ไม่เพียงพอจะชำระหนี้' }))
}

function editCounterparty(value: string) {
  fireEvent.change(screen.getByPlaceholderText('ระบุชื่อเจ้าหนี้ (บุคคลหรือสถาบัน)'), { target: { value } })
}

async function confirmSubmit(call: number) {
  const button = screen.getByRole('button', { name: 'ยื่นคำขอ' })
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.click(button)
  fireEvent.click(await screen.findByRole('button', { name: 'ยืนยันคำขอ' }))
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(call))
}

describe('retrying a debt-mediation submission', () => {
  beforeEach(() => {
    process.env.NEXT_PUBLIC_LIFF_ID = 'test-liff-id'
    submit.mockReset()
    window.scrollTo = vi.fn()
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/locations/provinces')) return jsonResponse([{ PROVINCE_ID: 74, PROVINCE_THAI: 'สกลนคร' }])
      if (url.includes('/liff/consent')) return jsonResponse({ text: 'ข้อความแจ้ง', version: 'liff-pdpa-3' })
      return submit(init!)
    }))
  })
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('sends the same id after a lost reply, and says in Thai that pressing again is safe', async () => {
    submit.mockRejectedValueOnce(new TypeError('Failed to fetch')).mockResolvedValueOnce(SAVED())
    render(<LiffDebtMediationPage />)
    await fillForm()

    await confirmSubmit(1)
    expect(await screen.findByText(SUBMIT_UNKNOWN_MESSAGE)).toBeInTheDocument()
    await confirmSubmit(2)

    expect(await screen.findByText('ลงทะเบียนสำเร็จ')).toBeInTheDocument()
    expect(sent(0).id).toBeTruthy()
    expect(sent(1)).toEqual(sent(0))
  })

  it('treats a gateway page and a cut-off success reply as an unknown result', async () => {
    submit
      .mockResolvedValueOnce(new Response('<html>504 Gateway Timeout</html>', { status: 504 }))
      .mockResolvedValueOnce(new Response('{"id": 9, "sta', { status: 201 }))
    render(<LiffDebtMediationPage />)
    await fillForm()

    for (const call of [1, 2]) {
      await confirmSubmit(call)
      expect(await screen.findByText(SUBMIT_UNKNOWN_MESSAGE)).toBeInTheDocument()
    }
    expect(screen.queryByText(/504/)).not.toBeInTheDocument()
    expect(sent(1).id).toBe(sent(0).id)
  })

  it('asks before sending edited details as a second case', async () => {
    submit
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(CONFLICT())
      .mockResolvedValueOnce(SAVED())
    render(<LiffDebtMediationPage />)
    await fillForm()
    await confirmSubmit(1)
    editCounterparty('นายทุนคนใหม่')
    await confirmSubmit(2)

    // The same id lets the server notice that the first attempt was saved.
    expect(sent(1).id).toBe(sent(0).id)
    expect(await screen.findByText('พบคำร้องที่ส่งไปแล้ว')).toBeInTheDocument()
    expect(screen.queryByText('ลงทะเบียนสำเร็จ')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'ส่งคำร้องใหม่' }))
    expect(screen.queryByText('พบคำร้องที่ส่งไปแล้ว')).not.toBeInTheDocument()
    await confirmSubmit(3)

    expect(await screen.findByText('ลงทะเบียนสำเร็จ')).toBeInTheDocument()
    expect(sent(2).id).not.toBe(sent(0).id)
    expect(sent(2).body.counterparty_name).toBe('นายทุนคนใหม่')
  })

  it('can settle for the case that was already saved', async () => {
    submit.mockRejectedValueOnce(new TypeError('Failed to fetch')).mockResolvedValueOnce(CONFLICT())
    render(<LiffDebtMediationPage />)
    await fillForm()
    await confirmSubmit(1)
    editCounterparty('นายทุนคนใหม่')
    await confirmSubmit(2)

    fireEvent.click(await screen.findByRole('button', { name: 'ตรวจสอบคำร้องเดิม' }))

    expect(await screen.findByText('ลงทะเบียนสำเร็จ')).toBeInTheDocument()
    expect(submit).toHaveBeenCalledTimes(2)
  })

  it('gives a deliberate second case its own id, even with the same details', async () => {
    submit.mockImplementation(async () => SAVED())
    render(<LiffDebtMediationPage />)
    await fillForm()
    await confirmSubmit(1)
    fireEvent.click(await screen.findByRole('button', { name: 'ลงทะเบียนคำขอใหม่' }))
    await fillForm()
    await confirmSubmit(2)

    expect(sent(1).body).toEqual(sent(0).body)
    expect(sent(1).id).not.toBe(sent(0).id)
  })
})
