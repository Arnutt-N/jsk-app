// @vitest-environment jsdom
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/components/ui/Toast';
import BroadcastCreatePage from '../new/page';

const routerMock = vi.hoisted(() => ({
    push: vi.fn(),
}));

vi.mock('next/navigation', () => ({
    useRouter: () => routerMock,
}));

function jsonResponse(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
    });
}

/**
 * Walks the 4-step wizard to the final review step, then presses the
 * dry-run button. Asserts the POST body carries dry_run:true, the preview
 * box renders, and no navigation to a real broadcast happens.
 */
async function walkToDryRun(user: ReturnType<typeof userEvent.setup>) {
    // step 0: message type - text is default-selected, just advance
    await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);

    // step 1: title + text content (target by placeholder - labels are
    // unassociated <label> elements)
    const titleInput = screen.getByPlaceholderText('เช่น แจ้งข่าวสารประจำเดือน');
    await user.type(titleInput, 'ทดสอบ dry-run');
    const contentArea = screen.getByPlaceholderText('พิมพ์ข้อความที่ต้องการส่ง...');
    await user.type(contentArea, 'สวัสดี');
    await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);

    // step 2: audience - default "all", advance
    await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);

    // step 3: review + send - press dry-run
    const dryRunBtn = await screen.findByRole('button', { name: 'ทดลองส่ง' });
    await user.click(dryRunBtn);
}

describe('BroadcastCreatePage dry-run button', () => {
    beforeEach(() => {
        vi.restoreAllMocks();
        routerMock.push.mockClear();
    });

    it('sends dry_run:true, shows preview, does not navigate', async () => {
        const fetchMock = vi.fn().mockResolvedValue(
            jsonResponse({
                dry_run: true,
                title: 'ทดสอบ dry-run',
                message_type: 'text',
                estimated_recipients: null,
                messages_valid: true,
            })
        );
        vi.stubGlobal('fetch', fetchMock);
        const user = userEvent.setup();

        render(
            <ToastProvider>
                <BroadcastCreatePage />
            </ToastProvider>
        );

        await walkToDryRun(user);

        await waitFor(() => {
            expect(fetchMock).toHaveBeenCalledWith(
                '/api/v1/admin/broadcasts',
                expect.objectContaining({
                    method: 'POST',
                    body: expect.stringContaining('"dry_run":true'),
                })
            );
        });

        expect(await screen.findByText(/ผลทดลองส่ง/)).toBeDefined();
        expect(routerMock.push).not.toHaveBeenCalled();
    });

    it('blocks malformed Flex JSON and avoids empty-object fallback', async () => {
        const user = userEvent.setup();
        render(
            <ToastProvider>
                <BroadcastCreatePage />
            </ToastProvider>
        );

        await user.click(screen.getByText('Flex Message'));
        await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);

        await user.type(screen.getByPlaceholderText('เช่น แจ้งข่าวสารประจำเดือน'), 'Flex Campaign');
        const flexArea = screen.getByPlaceholderText('{"type": "bubble", "body": { ... }}');
        await user.click(flexArea);
        await user.paste('{not-valid-json');

        const nextBtn = screen.getByRole('button', { name: /ถัดไป/ }) as HTMLButtonElement;
        expect(nextBtn.disabled).toBe(true);
        expect(screen.getByText('รูปแบบ Flex JSON ไม่ถูกต้อง')).toBeDefined();
    });

    it('counts UTF-16 code units cleanly (5000 passes, 5001 blocks)', async () => {
        const user = userEvent.setup();
        render(
            <ToastProvider>
                <BroadcastCreatePage />
            </ToastProvider>
        );

        await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
        await user.type(screen.getByPlaceholderText('เช่น แจ้งข่าวสารประจำเดือน'), 'UTF16 Test');
        const area = screen.getByPlaceholderText('พิมพ์ข้อความที่ต้องการส่ง...');

        // 4998 ASCII + 1 surrogate pair (2 UTF-16 units) = 5000 UTF-16 units
        await user.click(area);
        await user.paste(`${'a'.repeat(4998)}\uD83D\uDE00`);
        const nextBtn = screen.getByRole('button', { name: /ถัดไป/ }) as HTMLButtonElement;
        expect(nextBtn.disabled).toBe(false);

        // Adding 1 char -> 5001 UTF-16 units must block advancing
        await user.type(area, 'b');
        expect(nextBtn.disabled).toBe(true);
    });

    it('reports failure and blocks submit when server dry-run returns messages_valid=false', async () => {
        const fetchMock = vi.fn().mockResolvedValue(
            jsonResponse({
                dry_run: true,
                title: 'Bad Server Payload',
                message_type: 'text',
                estimated_recipients: null,
                messages_valid: false,
                validation_error: 'Broadcast has no valid messages: reply object invalid',
            })
        );
        vi.stubGlobal('fetch', fetchMock);
        const user = userEvent.setup();

        render(
            <ToastProvider>
                <BroadcastCreatePage />
            </ToastProvider>
        );

        await user.click(screen.getByText('Reply Object'));
        await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
        await user.type(screen.getByPlaceholderText('เช่น แจ้งข่าวสารประจำเดือน'), 'Bad Server Payload');
        await user.type(screen.getByPlaceholderText('flex_welcome (ไม่ต้องใส่ $)'), 'bad_obj');
        await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);
        await user.click(screen.getAllByRole('button', { name: /ถัดไป/ })[0]);

        await user.click(await screen.findByRole('button', { name: 'ทดลองส่ง' }));

        expect(await screen.findByText(/ไม่ผ่านการตรวจสอบ/)).toBeDefined();
        expect(await screen.findByText('ข้อความไม่ผ่านเกณฑ์ของ LINE')).toBeDefined();
        expect((screen.getByRole('button', { name: /ส่งเลย/ }) as HTMLButtonElement).disabled).toBe(true);
    });
});
