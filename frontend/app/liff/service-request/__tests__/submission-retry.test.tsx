// @vitest-environment jsdom
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import LiffServiceRequest from '../page';
import { PRIVACY_NOTICE_URL } from '@/components/liff/PrivacyNotice';
import { SUBMIT_UNKNOWN_MESSAGE } from '@/lib/liff/submission-retry';
import standardIntake from '@/lib/liff/__tests__/standard-intake.json';

vi.mock('@/hooks/useLiffInit', () => ({
  useLiffInit: () => ({ idToken: 'tok', initDone: true, profile: null, isInLineApp: true, setIsInLineApp: vi.fn() }),
  getWindowLiff: () => undefined,
}));
vi.mock('@/hooks/useAutoCloseCountdown', () => ({ useAutoCloseCountdown: () => ({}) }));
vi.mock('@/hooks/useLiffLeave', () => ({
  useLiffLeave: () => ({
    leaveOpen: false, requestLeave: vi.fn(), cancelLeave: vi.fn(), confirmLeave: vi.fn(),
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
vi.mock('@/components/ui/Toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }));
const submitMock = vi.fn();
vi.mock('@/lib/liff/submit-service-request', () => ({
  submitServiceRequest: (...args: unknown[]) => submitMock(...args),
}));

const originalFetch = global.fetch;
function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}
function pickFirstRealOption(select: HTMLElement) {
  const opts = (select as HTMLSelectElement).querySelectorAll('option');
  fireEvent.change(select, { target: { value: opts[1].value } });
}
async function reachSubmitStep(container: HTMLElement) {
  fireEvent.change(container.querySelector('select[name="prefix"]')!, { target: { value: standardIntake.prefix } });
  fireEvent.change(container.querySelector('input[name="firstname"]')!, { target: { value: standardIntake.firstname } });
  fireEvent.change(container.querySelector('input[name="lastname"]')!, { target: { value: standardIntake.lastname } });
  fireEvent.change(container.querySelector('input[name="phone_number"]')!, { target: { value: standardIntake.phone_number } });
  fireEvent.change(container.querySelector('input[name="email"]')!, { target: { value: standardIntake.email } });
  fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }));
  await waitFor(() => expect(container.querySelectorAll('select').length).toBeGreaterThanOrEqual(3));
  fireEvent.change(container.querySelector('select[name="agency"]')!, {
    target: { value: standardIntake.agency },
  });
  await waitFor(() => expect(container.querySelectorAll('select')[1].querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelectorAll('select')[1], { target: { value: '1' } });
  await waitFor(() => expect(container.querySelectorAll('select')[2].querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelectorAll('select')[2], { target: { value: '10' } });
  await waitFor(() => expect(container.querySelector('select[name="sub_district"]')!.querySelectorAll('option').length).toBe(2));
  fireEvent.change(container.querySelector('select[name="sub_district"]')!, { target: { value: '100' } });
  fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }));
  await waitFor(() => expect(container.querySelector('select[name="topic_category"]')).not.toBeNull());
  pickFirstRealOption(container.querySelector('select[name="topic_category"]')!);
  await waitFor(() => expect(container.querySelector('select[name="topic_subcategory"]')!.querySelectorAll('option').length).toBeGreaterThan(1));
  pickFirstRealOption(container.querySelector('select[name="topic_subcategory"]')!);
  fireEvent.change(container.querySelector('[name="description"]')!, { target: { value: 'รายละเอียดคำร้องทดสอบ' } });
  fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'ยื่นคำขอ' })).toBeTruthy());
}

async function confirmSubmit() {
  // A failed submit leaves the button disabled until `setSubmitting(false)`
  // renders. Wait for it, or a click under CI load lands on a disabled button
  // and the confirm dialog never opens.
  const submitButton = screen.getByRole('button', { name: 'ยื่นคำขอ' });
  await waitFor(() => expect(submitButton).toBeEnabled());
  fireEvent.click(submitButton);
  await waitFor(() => expect(screen.getByRole('button', { name: 'ยืนยันคำขอ' })).toBeTruthy());
  fireEvent.click(screen.getByRole('button', { name: 'ยืนยันคำขอ' }));
}

describe('retrying a service-request submission', () => {
  beforeEach(() => {
    submitMock.mockReset();
    global.fetch = (async (url: string) => {
      if (String(url).includes('/api/v1/locations/provinces')) {
        return jsonResponse(200, [{ PROVINCE_ID: 1, PROVINCE_THAI: 'กทม' }]);
      }
      return originalFetch(url);
    }) as unknown as typeof fetch;
    window.scrollTo = vi.fn();
  });
  afterEach(() => { global.fetch = originalFetch; });

  it('keeps one id through edits and asks before filing edited details as a new case', { timeout: 25000 }, async () => {
    submitMock
      .mockRejectedValueOnce(new Error('network lost'))
      .mockRejectedValueOnce(new Error('network lost'))
      .mockResolvedValueOnce(jsonResponse(409, {
        detail: { code: 'SUBMISSION_PAYLOAD_CONFLICT', message: 'ข้อมูลไม่ตรงกับเดิม' },
      }))
      .mockResolvedValue(jsonResponse(201, {}));
    const { container } = render(<LiffServiceRequest />);
    await reachSubmitStep(container);

    await confirmSubmit();
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1));
    const firstId = submitMock.mock.calls[0][2] as string;
    expect(submitMock.mock.calls[0][0]).toMatchObject({
      ...standardIntake,
      line_user_id: null,
      attachments: [],
    });

    expect(await screen.findByText(SUBMIT_UNKNOWN_MESSAGE)).toBeTruthy();
    await confirmSubmit();
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2));
    expect(submitMock.mock.calls[1][2]).toBe(firstId);

    fireEvent.click(screen.getByRole('button', { name: 'กลับ' }));
    await waitFor(() => expect(container.querySelector('[name="description"]')).not.toBeNull());
    fireEvent.change(container.querySelector('[name="description"]')!, { target: { value: 'รายละเอียดที่แก้ไขแล้ว' } });
    fireEvent.click(screen.getByRole('button', { name: 'ถัดไป' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'ยื่นคำขอ' })).toBeTruthy());
    await confirmSubmit();
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(3));
    expect(submitMock.mock.calls[2][2]).toBe(firstId);

    expect(await screen.findByText(/พบคำร้องที่ส่งไปแล้ว/)).toBeTruthy();
    expect(screen.queryByText('เกิดข้อผิดพลาด')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'ส่งคำร้องใหม่' }));
    expect(screen.queryByText(/พบคำร้องที่ส่งไปแล้ว/)).toBeNull();
    await confirmSubmit();
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(4));
    expect(submitMock.mock.calls[3][2]).not.toBe(firstId);
    expect(submitMock.mock.calls[3][0]).toMatchObject({ description: 'รายละเอียดที่แก้ไขแล้ว' });
  });
});

describe('privacy notice', () => {
  beforeEach(() => {
    submitMock.mockReset();
    submitMock.mockResolvedValue(jsonResponse(201, {}));
    global.fetch = (async (url: string) => {
      if (String(url).includes('/api/v1/locations/provinces')) {
        return jsonResponse(200, [{ PROVINCE_ID: 1, PROVINCE_THAI: 'กทม' }]);
      }
      if (String(url).includes('/api/v1/liff/consent')) {
        return jsonResponse(200, { text: 'ข้อความแจ้งให้ทราบที่แอดมินแก้', version: 'pdpa-0123456789ab' });
      }
      return originalFetch(url);
    }) as unknown as typeof fetch;
    window.scrollTo = vi.fn();
  });
  afterEach(() => { global.fetch = originalFetch; });

  it('sends the version of the sentence shown on the submit step', { timeout: 25000 }, async () => {
    const { container } = render(<LiffServiceRequest />);
    await reachSubmitStep(container);
    expect(screen.getByText('ข้อความแจ้งให้ทราบที่แอดมินแก้')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'ประกาศความเป็นส่วนตัว' }).getAttribute('href')).toBe(PRIVACY_NOTICE_URL);

    await confirmSubmit();

    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1));
    expect(submitMock.mock.calls[0][0]).toMatchObject({ consent_version: 'pdpa-0123456789ab' });
  });
});
