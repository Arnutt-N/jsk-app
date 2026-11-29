// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import BroadcastListPage from '../page';
import { shouldApplyQueryRefresh } from '@/lib/query-epoch';
import { isoToYMD } from '@/lib/utils';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock('@/components/ui/Toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

vi.mock('@/components/ui/CalendarPickerTH', () => ({
  default: function MockCalendarPicker({
    value,
    onChange,
    ariaLabel,
  }: {
    value: string | null;
    onChange: (val: string | null) => void;
    ariaLabel?: string;
  }) {
    return (
      <input
        type="date"
        aria-label={ariaLabel || 'วันที่'}
        value={value ? isoToYMD(value) : ''}
        onChange={(e) => onChange(e.target.value ? new Date(`${e.target.value}T00:00:00`).toISOString() : null)}
      />
    );
  },
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const row = (id: number, title: string, status: string) => ({
  id,
  title,
  message_type: 'text',
  content: { text: 'สวัสดี' },
  target_audience: 'all',
  target_filter: null,
  scheduled_at: null,
  sent_at: null,
  status,
  total_recipients: 10,
  success_count: status === 'completed' ? 10 : 0,
  failure_count: 0,
  created_by: 1,
  created_at: '2026-11-29T07:44:00+07:00',
  updated_at: null,
});

describe('shouldApplyQueryRefresh', () => {
  it('allows refresh only when both epoch and filter key match', () => {
    expect(
      shouldApplyQueryRefresh({ epoch: 2, key: 'status=completed' }, { epoch: 2, key: 'status=completed' }),
    ).toBe(true);
    expect(
      shouldApplyQueryRefresh({ epoch: 3, key: 'status=completed' }, { epoch: 2, key: 'status=completed' }),
    ).toBe(false);
    expect(
      shouldApplyQueryRefresh({ epoch: 2, key: 'status=draft' }, { epoch: 2, key: 'status=completed' }),
    ).toBe(false);
  });
});

describe('BroadcastListPage action refresh ownership across filter change', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('prevents an in-flight send action from re-fetching under the stale pre-filter query closure and locks modal cancel while loading', async () => {
    const user = userEvent.setup();
    const sendDeferred = deferred<Response>();
    const requestedUrls: string[] = [];

    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      const target = String(url);
      requestedUrls.push(`${init?.method ?? 'GET'} ${target}`);
      if (target.endsWith('/1/send') && init?.method === 'POST') {
        return sendDeferred.promise;
      }
      if (target.includes('status=completed')) {
        return Promise.resolve(
          jsonResponse({ items: [row(99, 'แคมเปญที่ส่งแล้ว', 'completed')], total: 1 }),
        );
      }
      return Promise.resolve(
        jsonResponse({ items: [row(1, 'ร่างแคมเปญเดิม', 'draft')], total: 1 }),
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<BroadcastListPage />);
    expect(await screen.findByText('ร่างแคมเปญเดิม')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'ส่งเลย' }));
    const dialog = await screen.findByRole('dialog');
    const confirmSendBtn = within(dialog).getByRole('button', { name: 'ส่งเลย' });
    await user.click(confirmSendBtn);

    // While POST /send is in flight, cancel button is disabled so user cannot dismiss mid-action.
    expect(within(dialog).getByRole('button', { name: 'ยกเลิก' })).toBeDisabled();

    // Simulate filter changing while action response is still pending.
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'completed' } });
    expect(await screen.findByText('แคมเปญที่ส่งแล้ว')).toBeInTheDocument();

    const listCallsAfterFilter = requestedUrls.filter((u) => u.startsWith('GET /api/v1/admin/broadcasts')).length;

    await act(async () => {
      sendDeferred.resolve(jsonResponse({ ok: true }));
      await sendDeferred.promise;
    });

    await waitFor(() => {
      const callsAfterSend = requestedUrls.slice(listCallsAfterFilter + 1);
      // Every list fetch triggered after switching to 'completed' MUST carry status=completed.
      const staleAllFetch = callsAfterSend.filter(
        (u) => u.startsWith('GET /api/v1/admin/broadcasts') && !u.includes('status=completed'),
      );
      expect(staleAllFetch).toHaveLength(0);
    });
    expect(screen.getByText('แคมเปญที่ส่งแล้ว')).toBeInTheDocument();
    expect(screen.queryByText('ร่างแคมเปญเดิม')).not.toBeInTheDocument();
  });
});
