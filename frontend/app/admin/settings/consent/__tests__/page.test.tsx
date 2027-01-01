// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/components/ui/Toast';
import ConsentSettingsPage from '../page';

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('ConsentSettingsPage', () => {
    it('calls the sentence a notice, not a consent', async () => {
        const saved = { text: 'ข้อความที่ใช้อยู่', version: 'liff-pdpa-3', default_text: 'ข้อความเริ่มต้น' };
        vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(saved), {
            headers: { 'Content-Type': 'application/json' },
        })));
        const { container } = render(
            <ToastProvider>
                <ConsentSettingsPage />
            </ToastProvider>
        );

        const field = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: /ข้อความแจ้งให้ทราบ/ });
        expect(field.value).toBe(saved.text);
        expect(screen.getByRole('heading', { name: 'ข้อความแจ้งให้ทราบ PDPA' })).toBeTruthy();
        expect(container.textContent).not.toContain('ยินยอม');
    });
});
