// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/components/ui/Toast';
import ChatIntakeSettingsPage from '../page';

const SWITCH_NAME = 'เปิดให้ทุกคนใช้';

/** A server holding the switch: PUT stores what was sent, GET reads it back. */
function mockServer(enabled: boolean, testAccounts = 0) {
    let state = { enabled, test_accounts: testAccounts };
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
        if (init?.method === 'PUT') state = { ...state, ...JSON.parse(String(init.body)) };
        return new Response(JSON.stringify(state), { headers: { 'Content-Type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    const saved = () => fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT').map(([, init]) => init?.body);
    return { saved };
}

function renderPage() {
    render(
        <ToastProvider>
            <ChatIntakeSettingsPage />
        </ToastProvider>
    );
}

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('ChatIntakeSettingsPage', () => {
    it('asks before opening the chat intake to everyone', async () => {
        const { saved } = mockServer(false, 2);
        const user = userEvent.setup();
        renderPage();

        const toggle = await screen.findByRole<HTMLInputElement>('checkbox', { name: SWITCH_NAME });
        expect(toggle.checked).toBe(false);
        expect(screen.getByText(/บัญชีทดสอบ 2 บัญชี/)).toBeTruthy();

        await user.click(toggle);
        expect(saved()).toEqual([]);
        await user.click(screen.getByRole('button', { name: 'เปิดใช้งาน' }));

        await waitFor(() => expect(toggle.checked).toBe(true));
        expect(saved()).toEqual([JSON.stringify({ enabled: true })]);
    });

    it('closes it without asking', async () => {
        const { saved } = mockServer(true);
        const user = userEvent.setup();
        renderPage();

        const toggle = await screen.findByRole<HTMLInputElement>('checkbox', { name: SWITCH_NAME });
        await user.click(toggle);

        await waitFor(() => expect(toggle.checked).toBe(false));
        expect(saved()).toEqual([JSON.stringify({ enabled: false })]);
    });
});
