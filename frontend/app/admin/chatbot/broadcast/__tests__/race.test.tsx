// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import BroadcastListPage from '../page';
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
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej });
  return { promise, resolve, reject };
}

function response(body: unknown): Response {
  return { ok: true, status: 200, json: async () => body } as unknown as Response;
}

const row = (id: number, title: string) => ({
  id,
  title,
  message_type: 'text',
  content: { text: 'สวัสดี' },
  target_audience: 'all',
  target_filter: null,
  scheduled_at: null,
  sent_at: '2026-09-03T07:44:00+07:00',
  status: 'completed',
  total_recipients: 10,
  success_count: 10,
  failure_count: 0,
  created_by: 1,
  created_at: '2026-09-03T07:44:00+07:00',
  updated_at: null,
});

const fetchMock = vi.fn();

/**
 * Starts the initial (older) list request, then changes the status filter to
 * start a newer one. Returns both deferred responses so the test controls the
 * order they land in.
 */
async function startTwoRequests() {
  const older = deferred<Response>();
  const newer = deferred<Response>();
  fetchMock.mockImplementation((url: string) =>
    String(url).includes('status=completed') ? newer.promise : older.promise,
  );
  render(<BroadcastListPage />);
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'completed' } });
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  return { older, newer };
}

describe('BroadcastListPage latest-request ownership', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
  });

  it('keeps the newest rows when an older successful response lands last', async () => {
    const { older, newer } = await startTwoRequests();

    await act(async () => {
      newer.resolve(response({ items: [row(2, 'แคมเปญใหม่')], total: 1 }));
      await newer.promise;
    });
    expect(await screen.findByText('แคมเปญใหม่')).toBeInTheDocument();

    await act(async () => {
      older.resolve(response({ items: [row(1, 'แคมเปญเก่า')], total: 1 }));
      await older.promise;
    });
    expect(screen.queryByText('แคมเปญเก่า')).not.toBeInTheDocument();
    expect(screen.getByText('แคมเปญใหม่')).toBeInTheDocument();
  });

  it('ignores an older failure that lands after the newest success', async () => {
    const { older, newer } = await startTwoRequests();

    await act(async () => {
      newer.resolve(response({ items: [row(2, 'แคมเปญใหม่')], total: 1 }));
      await newer.promise;
    });
    expect(await screen.findByText('แคมเปญใหม่')).toBeInTheDocument();

    await act(async () => {
      older.reject(new TypeError('network down'));
      await older.promise.catch(() => {});
    });
    expect(screen.queryByText('ไม่สามารถโหลดรายการ Broadcast ได้')).not.toBeInTheDocument();
    expect(screen.getByText('แคมเปญใหม่')).toBeInTheDocument();
  });
});
