import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { DEFAULT_CONSENT, useConsentText } from '../useConsentText';

describe('useConsentText', () => {
    afterEach(() => vi.unstubAllGlobals());

    it('shows the saved sentence with its own version', async () => {
        const saved = { text: 'ข้อความใหม่', version: 'pdpa-0123456789ab' };
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => saved }));

        const { result } = renderHook(() => useConsentText());

        await waitFor(() => expect(result.current).toEqual(saved));
    });

    it.each([
        ['an error response', vi.fn().mockResolvedValue({ ok: false })],
        ['no network', vi.fn().mockRejectedValue(new Error('offline'))],
    ])('keeps the default pair on %s', async (_name, fetchMock) => {
        vi.stubGlobal('fetch', fetchMock);

        const { result } = renderHook(() => useConsentText());

        await waitFor(() => expect(fetchMock).toHaveBeenCalled());
        expect(result.current).toEqual(DEFAULT_CONSENT);
    });
});
