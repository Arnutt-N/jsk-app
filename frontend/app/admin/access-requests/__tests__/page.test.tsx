import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { usePendingAccessRequests } from '@/hooks/usePendingAccessRequests';
import AccessRequestsPage from '../page';

const REQUEST = {
  id: 7,
  display_name: 'สมหญิง ใจดี',
  username: 'somying01',
  email: 'somying@example.com',
  phone_number: '081-234-5678',
  requested_role: 'AGENT',
  reason: null,
  status: 'PENDING',
  created_at: null,
};

describe('access requests', () => {
  let waiting: number;

  beforeEach(() => {
    waiting = 1;
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/pending-count')) return Response.json({ count: waiting });
      if (url.endsWith('/approve') || url.endsWith('/reject')) {
        waiting = 0;
        return Response.json({ ...REQUEST, status: 'APPROVED' });
      }
      return Response.json(waiting ? [REQUEST] : []);
    }));
  });

  it('shows the phone number, so the admin can hand over the first password', async () => {
    render(<AccessRequestsPage />);

    expect(await screen.findByText('081-234-5678')).toBeInTheDocument();
  });

  it('brings the number in the menu up to date after an answer', async () => {
    const menu = renderHook(() => usePendingAccessRequests(true, '/admin/access-requests'));
    await waitFor(() => expect(menu.result.current).toBe(1));
    render(<AccessRequestsPage />);

    fireEvent.click(await screen.findByRole('button', { name: 'ปฏิเสธ' }));
    fireEvent.click(screen.getByRole('button', { name: 'ปฏิเสธคำขอ' }));

    await waitFor(() => expect(menu.result.current).toBe(0));
  });
});
