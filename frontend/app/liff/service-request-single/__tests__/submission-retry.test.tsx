// @vitest-environment jsdom
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import LiffServiceRequestSingle from '../page';
import { DEFAULT_CONSENT } from '@/hooks/useConsentText';
import { SUBMIT_UNKNOWN_MESSAGE } from '@/lib/liff/submission-retry';
import standardIntake from '@/lib/liff/__tests__/standard-intake.json';

vi.mock('@/hooks/useLiffInit', () => ({
  useLiffInit: () => ({ idToken: 'tok', initDone: true, profile: null, isInLineApp: true }),
  getWindowLiff: () => undefined,
}));
vi.mock('@/hooks/useAutoCloseCountdown', () => ({ useAutoCloseCountdown: () => ({}) }));
vi.mock('@/hooks/useLiffLeave', () => ({
  useLiffLeave: () => ({
    leaveOpen: false, requestLeave: vi.fn(), cancelLeave: vi.fn(), confirmLeave: vi.fn(), closeWindow: vi.fn(),
  }),
}));
vi.mock('@/components/liff/LeaveConfirmDialog', () => ({ LeaveConfirmDialog: () => null }));
vi.mock('@/lib/liff/upload-media', () => ({
  uploadLiffMedia: vi.fn(), attachmentCapMessage: () => null, readErrorDetail: async () => null,
}));
vi.mock('@/lib/liff/location-cascade', () => ({
  fetchDistricts: async () => [
    { DISTRICT_ID: 10, PROVINCE_ID: 1, DISTRICT_THAI: 'เขต', DISTRICT_ENGLISH: 'K' },
  ],
  fetchSubDistricts: async () => [
    { SUB_DISTRICT_ID: 100, DISTRICT_ID: 10, SUB_DISTRICT_THAI: 'แขวง', SUB_DISTRICT_ENGLISH: 'K', POSTAL_CODE: '10100' },
  ],
}));
vi.mock('next/head', () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock('next/script', () => ({ default: () => null }));
vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }));
const submitMock = vi.fn();
vi.mock('@/lib/liff/submit-service-request', () => ({
  submitServiceRequest: (...args: unknown[]) => submitMock(...args),
}));

const originalFetch = global.fetch;
function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}
function pickOption(select: HTMLElement, value: string) {
  fireEvent.change(select, { target: { value } });
}
function pickFirstRealOption(select: HTMLElement) {
  const opts = (select as HTMLSelectElement).querySelectorAll('option');
  fireEvent.change(select, { target: { value: opts[1].value } });
}
async function fillValidForm(container: HTMLElement) {
  fireEvent.change(container.querySelector('select[name="prefix"]')!, { target: { value: 'นาย' } });
  fireEvent.change(container.querySelector('input[name="firstname"]')!, { target: { value: 'สมชาย' } });
  fireEvent.change(container.querySelector('input[name="lastname"]')!, { target: { value: 'ใจดี' } });
  fireEvent.change(container.querySelector('input[name="phone"]')!, { target: { value: '+66810000000' } });
  pickFirstRealOption(container.querySelector('select[name="agency"]')!);
  await waitFor(() => expect(container.querySelector('#province')!.querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelector('#province')!, { target: { value: '1' } });
  await waitFor(() => expect(container.querySelector('#district')!.querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelector('#district')!, { target: { value: '10' } });
  await waitFor(() => expect(container.querySelector('select[name="sub_district"]')!.querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelector('select[name="sub_district"]')!, { target: { value: '100' } });
  pickOption(container.querySelector('select[name="topic_category"]')!, standardIntake.topic_category);
  await waitFor(() => expect(container.querySelector('select[name="topic_subcategory"]')!.querySelectorAll('option').length).toBeGreaterThan(1));
  pickOption(container.querySelector('select[name="topic_subcategory"]')!, standardIntake.topic_subcategory);
  fireEvent.change(container.querySelector('[name="description"]')!, { target: { value: 'รายละเอียดคำร้องทดสอบ' } });
}

async function confirmSubmit(container: HTMLElement) {
  fireEvent.submit(container.querySelector('form')!);
  await waitFor(() => expect(screen.getByRole('button', { name: 'ยืนยันและส่งข้อมูล' })).toBeTruthy());
  fireEvent.click(screen.getByRole('button', { name: 'ยืนยันและส่งข้อมูล' }));
}

describe('retrying a single-page submission', () => {
  beforeEach(() => {
    submitMock.mockReset();
    global.fetch = (async (url: string) => {
      if (String(url).includes('/api/v1/locations/provinces')) {
        return jsonResponse(200, [{ PROVINCE_ID: 1, PROVINCE_THAI: 'กทม' }]);
      }
      if (String(url).endsWith('/taxonomy')) {
        return jsonResponse(200, {
          [standardIntake.topic_category]: [standardIntake.topic_subcategory],
        });
      }
      throw new Error('Unexpected fetch in single-page form test');
    }) as unknown as typeof fetch;
    window.scrollTo = vi.fn();
  });
  afterEach(() => { global.fetch = originalFetch; });

  it('submits standard answers and a Thai phone with its leading zero', async () => {
    submitMock.mockResolvedValue(jsonResponse(201, {}));
    const { container } = render(<LiffServiceRequestSingle />);
    await fillValidForm(container);

    const agencySelect = container.querySelector('select[name="agency"]') as HTMLSelectElement;
    expect(Array.from(agencySelect.options).slice(1).map((option) => option.value)).toEqual(
      ['ศูนย์ยุติธรรมชุมชน', 'ศูนย์ดำรงธรรม', 'สถานีตำรวจภูธร', 'ผู้นำชุมชนและจิตอาสา'],
    );
    fireEvent.change(agencySelect, { target: { value: standardIntake.agency } });
    fireEvent.change(container.querySelector('input[name="phone"]')!, {
      target: { value: `+66${standardIntake.phone_number.slice(1)}` },
    });
    fireEvent.change(container.querySelector('input[name="email"]')!, {
      target: { value: standardIntake.email },
    });

    expect(screen.getByText(DEFAULT_CONSENT.text)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'ประกาศความเป็นส่วนตัว' })).toBeTruthy();

    await confirmSubmit(container);

    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1));
    expect(submitMock.mock.calls[0][0]).toMatchObject({
      ...standardIntake,
      line_user_id: 'GUEST',
      consent_version: DEFAULT_CONSENT.version,
    });
    expect(submitMock.mock.calls[0][0]).not.toHaveProperty('phone');
  });

  it('keeps one id through edits and lets the citizen settle for the saved case', { timeout: 20000 }, async () => {
    submitMock
      .mockRejectedValueOnce(new Error('network lost'))
      .mockRejectedValueOnce(new Error('network lost'))
      .mockResolvedValueOnce(jsonResponse(409, {
        detail: { code: 'SUBMISSION_PAYLOAD_CONFLICT', message: 'ข้อมูลไม่ตรงกับเดิม' },
      }))
      .mockResolvedValue(jsonResponse(201, {}));
    const { container } = render(<LiffServiceRequestSingle />);
    await fillValidForm(container);

    await confirmSubmit(container);
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1));
    const firstId = submitMock.mock.calls[0][2] as string;

    expect(await screen.findByText(SUBMIT_UNKNOWN_MESSAGE)).toBeTruthy();
    await confirmSubmit(container);
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2));
    expect(submitMock.mock.calls[1][2]).toBe(firstId);

    fireEvent.change(container.querySelector('[name="description"]')!, { target: { value: 'รายละเอียดที่แก้ไขแล้ว' } });
    await confirmSubmit(container);
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(3));
    expect(submitMock.mock.calls[2][2]).toBe(firstId);

    expect(await screen.findByText(/พบคำร้องที่ส่งไปแล้ว/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'ตรวจสอบคำร้องเดิม' }));
    expect(await screen.findByText('บันทึกข้อมูลสำเร็จ')).toBeTruthy();
    expect(submitMock).toHaveBeenCalledTimes(3);
  });
});
