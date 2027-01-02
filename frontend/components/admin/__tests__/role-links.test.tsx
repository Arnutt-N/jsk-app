import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ProfileDropdown } from '@/app/admin/live-chat/_components/ProfileDropdown';
import { AssignModal } from '../AssignModal';
import { CommandPalette } from '../CommandPalette';
import UserMenu from '../UserMenu';

const session = vi.hoisted(() => ({ role: 'ADMIN' }));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { id: '1', username: 'u', role: session.role }, logout: vi.fn() }),
}));
vi.mock('@/components/providers', () => ({
  useTheme: () => ({ resolvedTheme: 'light', toggleTheme: vi.fn() }),
}));
vi.mock('@/lib/permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/permissions')>()),
  usePermissions: () => null,
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));

beforeEach(() => {
  localStorage.clear();
  // cmdk needs both, and jsdom has neither.
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
});

function menuLinks(menu: React.ReactElement): string[] {
  render(menu);
  fireEvent.click(screen.getByLabelText('Open profile menu'));
  return screen.getAllByRole('menuitem').flatMap((item) => item.getAttribute('href') ?? []);
}

describe('profile menus offer only pages the role can open', () => {
  it('leads an agent from live chat to their requests', () => {
    session.role = 'AGENT';
    expect(menuLinks(<ProfileDropdown />)).toEqual(['/admin/requests', '/admin/change-password']);
  });

  it('keeps the live chat menu of an administrator', () => {
    session.role = 'ADMIN';
    expect(menuLinks(<ProfileDropdown />)).toEqual(['/admin', '/admin/users', '/admin/change-password', '/admin/settings']);
  });

  it('leads an agent from the other pages back to live chat', () => {
    session.role = 'AGENT';
    expect(menuLinks(<UserMenu />)).toEqual(['/admin/live-chat', '/admin/change-password']);
  });
});

describe('command palette', () => {
  function openPalette(): void {
    render(<CommandPalette />);
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true });
  }

  it('offers the create form to an administrator', () => {
    session.role = 'ADMIN';
    openPalette();
    expect(screen.getByText('สร้างคำร้องใหม่')).toBeInTheDocument();
  });

  it('leaves out the create form and recent pages a director cannot open', () => {
    session.role = 'DIRECTOR';
    localStorage.setItem('jsk-cmd-recent', JSON.stringify(['/admin/users']));
    openPalette();

    expect(screen.queryByText('สร้างคำร้องใหม่')).not.toBeInTheDocument();
    expect(screen.queryByText(/จัดการผู้ใช้/)).not.toBeInTheDocument();
    expect(screen.getByText('จัดการคำร้อง')).toBeInTheDocument();
  });
});

describe('assign window', () => {
  it('does not offer a disabled account', async () => {
    const agent = { role: 'AGENT', active_tasks: 0, pending_tasks: 0, in_progress_tasks: 0 };
    vi.stubGlobal('fetch', vi.fn(async () => Response.json([
      { ...agent, id: 1, display_name: 'ยังทำงาน', is_active: true },
      { ...agent, id: 2, display_name: 'ปิดบัญชีแล้ว', is_active: false },
    ])));
    render(<AssignModal isOpen onClose={vi.fn()} onAssign={vi.fn()} />);

    await waitFor(() => expect(screen.getByText('ยังทำงาน')).toBeInTheDocument());
    expect(screen.queryByText('ปิดบัญชีแล้ว')).not.toBeInTheDocument();
  });
});
