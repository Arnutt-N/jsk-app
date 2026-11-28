// @vitest-environment jsdom
import { act, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import BroadcastDetailPage from '../[id]/page';

const paramsMock = vi.hoisted(() => ({ id: '1' }));
vi.mock('next/navigation', () => ({
  useParams: () => paramsMock,
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock('@/components/ui/Toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => { resolve = res; });
  return { promise, resolve };
}

function response(body: unknown): Response {
  return { ok: true, status: 200, json: async () => body } as unknown as Response;
}

const detail = (id: number, title: string) => ({
  id,
  title,
  message_type: 'text',
  content: { text: 'สวัสดี' },
  target_audience: 'all',
  target_filter: null,
  scheduled_at: null,
  sent_at: null,
  status: 'draft',
  total_recipients: 0,
  success_count: 0,
  failure_count: 0,
  created_by: 1,
  created_at: '2026-09-03T07:44:00+07:00',
  updated_at: null,
});

const fetchMock = vi.fn();

describe('BroadcastDetailPage latest-request ownership', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    paramsMock.id = '1';
    vi.stubGlobal('fetch', fetchMock);
  });

  it('keeps the current item when the previous item response lands last', async () => {
    const older = deferred<Response>();
    const newer = deferred<Response>();
    fetchMock
      .mockImplementationOnce(() => older.promise)
      .mockImplementationOnce(() => newer.promise);

    const { rerender } = render(<BroadcastDetailPage />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    paramsMock.id = '2';
    rerender(<BroadcastDetailPage />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    await act(async () => {
      newer.resolve(response(detail(2, 'แคมเปญใหม่')));
      await newer.promise;
    });
    expect(await screen.findByText('แคมเปญใหม่')).toBeInTheDocument();

    await act(async () => {
      older.resolve(response(detail(1, 'แคมเปญเก่า')));
      await older.promise;
    });
    expect(screen.queryByText('แคมเปญเก่า')).not.toBeInTheDocument();
    expect(screen.getByText('แคมเปญใหม่')).toBeInTheDocument();
  });
});
