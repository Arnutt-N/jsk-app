// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/components/ui/Toast';
import BroadcastCreatePage from '../new/page';

const routerMock = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => routerMock }));

// The real picker types into day/month/พ.ศ. fields; the composition and the
// emitted ISO are what this test needs, so a plain date input is enough.
vi.mock('@/components/ui/CalendarPickerTH', () => ({
  default: function MockCalendarPicker({
    onChange,
    ariaLabel,
  }: {
    onChange: (val: string | null) => void;
    ariaLabel?: string;
  }) {
    return (
      <input
        type="date"
        aria-label={ariaLabel || 'วันที่'}
        onChange={(e) =>
          onChange(e.target.value ? new Date(`${e.target.value}T00:00:00`).toISOString() : null)
        }
      />
    );
  },
}));

interface Campaign {
  id: number;
  status: string;
  scheduled_at: string | null;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

async function walkToReview(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
  await user.type(screen.getByPlaceholderText('เช่น แจ้งข่าวสารประจำเดือน'), 'ทดสอบ reconcile');
  await user.type(screen.getByPlaceholderText('พิมพ์ข้อความที่ต้องการส่ง...'), 'สวัสดี');
  await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
  await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
  await screen.findByRole('button', { name: 'ส่งเลย' });
}

describe('BroadcastCreatePage reconciliation after a lost response', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    routerMock.push.mockClear();
  });

  it('accepts a schedule the server stored even though its response was lost', async () => {
    let stored: Campaign | null = null;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url);
      if (target === '/api/v1/admin/broadcasts' && init?.method === 'POST') {
        return jsonResponse({ id: 7, status: 'draft', scheduled_at: null }, 201);
      }
      if (target === '/api/v1/admin/broadcasts/7/schedule') {
        const body = JSON.parse(String(init?.body));
        stored = { id: 7, status: 'scheduled', scheduled_at: body.scheduled_at };
        throw new TypeError('response lost after commit');
      }
      if (target === '/api/v1/admin/broadcasts/7') {
        return jsonResponse(stored);
      }
      throw new Error(`unexpected request ${target}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <ToastProvider>
        <BroadcastCreatePage />
      </ToastProvider>,
    );
    const user = userEvent.setup();
    await walkToReview(user);

    fireEvent.change(screen.getByLabelText('วันที่ตั้งเวลาส่ง'), { target: { value: '2026-12-01' } });
    fireEvent.change(screen.getByLabelText('เวลาที่ต้องการส่ง'), { target: { value: '10:00' } });
    await user.click(screen.getByRole('button', { name: 'ตั้งเวลาส่ง' }));

    await waitFor(() =>
      expect(routerMock.push).toHaveBeenCalledWith('/admin/chatbot/broadcast'),
    );
    expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith('/schedule'))).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u) === '/api/v1/admin/broadcasts/7')).toHaveLength(1);
    expect(stored).toMatchObject({ id: 7, status: 'scheduled' });
    expect(await screen.findByText(/สถานะล่าสุด/)).toBeInTheDocument();
  });

  it('reads the stored status when a send response is lost after the server accepted it', async () => {
    let stored: Campaign | null = null;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url);
      if (target === '/api/v1/admin/broadcasts' && init?.method === 'POST') {
        return jsonResponse({ id: 7, status: 'draft', scheduled_at: null }, 201);
      }
      if (target === '/api/v1/admin/broadcasts/7/send') {
        stored = { id: 7, status: 'sending', scheduled_at: null };
        throw new TypeError('response lost after commit');
      }
      if (target === '/api/v1/admin/broadcasts/7') {
        return jsonResponse(stored);
      }
      throw new Error(`unexpected request ${target}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <ToastProvider>
        <BroadcastCreatePage />
      </ToastProvider>,
    );
    const user = userEvent.setup();
    await walkToReview(user);

    await user.click(screen.getByRole('button', { name: 'ส่งเลย' }));

    await waitFor(() =>
      expect(routerMock.push).toHaveBeenCalledWith('/admin/chatbot/broadcast'),
    );
    expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith('/send'))).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u) === '/api/v1/admin/broadcasts/7')).toHaveLength(1);
    expect(stored).toMatchObject({ id: 7, status: 'sending' });
    expect(await screen.findByText(/สถานะล่าสุด/)).toBeInTheDocument();
  });

  it('recognizes a schedule that already progressed to completed when scheduled_at matches', async () => {
    let stored: Campaign | null = null;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url);
      if (target === '/api/v1/admin/broadcasts' && init?.method === 'POST') {
        return jsonResponse({ id: 8, status: 'draft', scheduled_at: null }, 201);
      }
      if (target === '/api/v1/admin/broadcasts/8/schedule') {
        const body = JSON.parse(String(init?.body));
        stored = { id: 8, status: 'completed', scheduled_at: body.scheduled_at };
        throw new TypeError('response lost after background execution');
      }
      if (target === '/api/v1/admin/broadcasts/8') {
        return jsonResponse(stored);
      }
      throw new Error(`unexpected request ${target}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <ToastProvider>
        <BroadcastCreatePage />
      </ToastProvider>,
    );
    const user = userEvent.setup();
    await walkToReview(user);

    fireEvent.change(screen.getByLabelText('วันที่ตั้งเวลาส่ง'), { target: { value: '2026-12-01' } });
    fireEvent.change(screen.getByLabelText('เวลาที่ต้องการส่ง'), { target: { value: '10:00' } });
    await user.click(screen.getByRole('button', { name: 'ตั้งเวลาส่ง' }));

    await waitFor(() =>
      expect(routerMock.push).toHaveBeenCalledWith('/admin/chatbot/broadcast'),
    );
    expect(await screen.findByText(/ตั้งเวลาส่งแล้ว และระบบเริ่มดำเนินการแล้ว/)).toBeInTheDocument();
  });

  it('does not treat a scheduled or cancelled campaign as an immediate send success', async () => {
    for (const staleStatus of ['scheduled', 'cancelled']) {
      routerMock.push.mockClear();
      const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
        const target = String(url);
        if (target === '/api/v1/admin/broadcasts' && init?.method === 'POST') {
          return jsonResponse({ id: 9, status: 'draft', scheduled_at: null }, 201);
        }
        if (target === '/api/v1/admin/broadcasts/9/send') {
          return jsonResponse({ detail: 'send conflict' }, 409);
        }
        if (target === '/api/v1/admin/broadcasts/9') {
          return jsonResponse({ id: 9, status: staleStatus, scheduled_at: '2026-12-01T03:00:00Z' });
        }
        throw new Error(`unexpected request ${target}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      const { unmount } = render(
        <ToastProvider>
          <BroadcastCreatePage />
        </ToastProvider>,
      );
      const user = userEvent.setup();
      await walkToReview(user);
      await user.click(screen.getByRole('button', { name: 'ส่งเลย' }));

      expect(await screen.findByText(/ไม่สามารถส่งทันทีได้/)).toBeInTheDocument();
      expect(routerMock.push).not.toHaveBeenCalled();
      unmount();
    }
  });
});
