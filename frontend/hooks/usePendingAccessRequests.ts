'use client';

import { useEffect, useState } from 'react';

import { apiFetch } from '@/lib/api-error';

/** Fired on `document` after an access request is approved or rejected. */
export const ACCESS_REQUEST_ANSWERED = 'jsk:access-request-answered';

/**
 * How many access requests wait for an answer. Asks again on every page change
 * and after an answer; stays at the last known number when the server is silent.
 */
export function usePendingAccessRequests(enabled: boolean, pathname: string): number {
  const [count, setCount] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let isCurrent = true;
    const load = async () => {
      const result = await apiFetch<{ count: number }>('/admin/access-requests/pending-count');
      if (isCurrent && result.ok) setCount(result.data.count);
    };
    void load();
    document.addEventListener(ACCESS_REQUEST_ANSWERED, load);
    return () => {
      isCurrent = false;
      document.removeEventListener(ACCESS_REQUEST_ANSWERED, load);
    };
  }, [enabled, pathname]);

  return enabled ? count : 0;
}
