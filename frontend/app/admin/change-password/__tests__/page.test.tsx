import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import ChangePasswordPage from '../page';

const spies = vi.hoisted(() => ({ logout: vi.fn(), toast: vi.fn(), fetch: vi.fn() }));

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ logout: spies.logout }) }));
vi.mock('@/components/ui/Toast', () => ({ useToast: () => ({ toast: spies.toast }) }));

function submit(current: string, next: string, confirm = next): void {
  render(<ChangePasswordPage />);
  fireEvent.change(screen.getByLabelText(/^รหัสผ่านปัจจุบัน/), { target: { value: current } });
  fireEvent.change(screen.getByLabelText(/^รหัสผ่านใหม่/), { target: { value: next } });
  fireEvent.change(screen.getByLabelText(/^ยืนยันรหัสผ่านใหม่/), { target: { value: confirm } });
  fireEvent.click(screen.getByRole('button', { name: 'เปลี่ยนรหัสผ่าน' }));
}

describe('change my password', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', spies.fetch);
  });

  it('sends both passwords, then ends the session', async () => {
    spies.fetch.mockResolvedValue(Response.json({ detail: 'ok' }));
    submit('given-by-admin', 'chosen-by-me');

    await waitFor(() => expect(spies.logout).toHaveBeenCalledOnce());
    const [url, init] = spies.fetch.mock.calls[0];
    expect(url).toMatch(/\/auth\/change-password$/);
    expect(JSON.parse(init.body)).toEqual({ current_password: 'given-by-admin', new_password: 'chosen-by-me' });
    expect(spies.toast).toHaveBeenCalledWith(expect.objectContaining({ variant: 'success' }));
  });

  it('shows why the server refused and stays signed in', async () => {
    spies.fetch.mockResolvedValue(Response.json({ detail: 'รหัสผ่านปัจจุบันไม่ถูกต้อง' }, { status: 400 }));
    submit('wrong', 'chosen-by-me');

    expect(await screen.findByText('รหัสผ่านปัจจุบันไม่ถูกต้อง')).toBeInTheDocument();
    expect(spies.logout).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'เปลี่ยนรหัสผ่าน' })).toBeEnabled();
  });

  it.each([
    ['', 'chosen-by-me', 'chosen-by-me', 'กรุณากรอกรหัสผ่านปัจจุบัน'],
    ['given-by-admin', 'short', 'short', 'รหัสผ่านใหม่ต้องมีอย่างน้อย 8 ตัวอักษร'],
    ['given-by-admin', 'ก'.repeat(25), 'ก'.repeat(25), 'รหัสผ่านใหม่ยาวเกินไป (ภาษาไทยไม่เกิน 24 ตัวอักษร ภาษาอังกฤษไม่เกิน 72)'],
    ['given-by-admin', 'chosen-by-me', 'chosen-by-you', 'รหัสผ่านใหม่ทั้งสองช่องไม่ตรงกัน'],
  ])('checks the form before it asks the server (%#)', (current, next, confirm, message) => {
    submit(current, next, confirm);

    expect(screen.getByText(message)).toBeInTheDocument();
    expect(spies.fetch).not.toHaveBeenCalled();
  });
});
