import { renderHook, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import { useOperatorRoster } from '../useOperatorRoster';

const NOBODY_ONLINE: never[] = [];

it('does not offer a disabled account for a transfer', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json([
    { id: 2, display_name: 'ยังทำงาน', is_active: true },
    { id: 3, display_name: 'ปิดบัญชีแล้ว', is_active: false },
  ])));

  const { result } = renderHook(() => useOperatorRoster(NOBODY_ONLINE, 1, true));

  await waitFor(() => expect(result.current.operators).toHaveLength(1));
  expect(result.current.operators[0].display_name).toBe('ยังทำงาน');
});
