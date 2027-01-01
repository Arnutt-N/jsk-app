// @vitest-environment jsdom
import { cleanup, createEvent, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { PRIVACY_NOTICE_URL, PrivacyNotice } from '../PrivacyNotice';

function clickLink(liff?: { isInClient: () => boolean; openWindow: ReturnType<typeof vi.fn> }) {
    vi.stubGlobal('liff', liff);
    render(<PrivacyNotice text="ข้อความแจ้งให้ทราบ" />);
    const link = screen.getByRole('link', { name: 'ประกาศความเป็นส่วนตัว' });
    const click = createEvent.click(link);
    fireEvent(link, click);
    return { link, click };
}

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('PrivacyNotice', () => {
    it('shows the sentence and opens the notice in a new tab in a browser', () => {
        const openWindow = vi.fn();
        const { link, click } = clickLink({ isInClient: () => false, openWindow });

        expect(screen.getByText('ข้อความแจ้งให้ทราบ')).toBeTruthy();
        expect(link.getAttribute('href')).toBe(PRIVACY_NOTICE_URL);
        expect(link.getAttribute('target')).toBe('_blank');
        expect(link.getAttribute('rel')).toBe('noopener noreferrer');
        expect(click.defaultPrevented).toBe(false);
        expect(openWindow).not.toHaveBeenCalled();
    });

    it('opens outside the LINE page, so the half-filled form stays open', () => {
        const openWindow = vi.fn();
        const { click } = clickLink({ isInClient: () => true, openWindow });

        expect(click.defaultPrevented).toBe(true);
        expect(openWindow).toHaveBeenCalledWith({ url: PRIVACY_NOTICE_URL, external: true });
    });

    it('falls back to the plain link when LINE cannot open the window', () => {
        const openWindow = vi.fn(() => {
            throw new Error('liff.init() is not finished');
        });

        expect(clickLink({ isInClient: () => true, openWindow }).click.defaultPrevented).toBe(false);
    });

    it('is still a plain link when the LINE script did not load', () => {
        expect(clickLink(undefined).click.defaultPrevented).toBe(false);
    });
});
