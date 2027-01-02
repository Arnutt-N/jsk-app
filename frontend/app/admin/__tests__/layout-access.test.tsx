import { render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import AdminLayout from '../layout';

const session = vi.hoisted(() => ({ role: 'AGENT', pathname: '/admin', replace: vi.fn() }));

vi.mock('@/contexts/AuthContext', () => ({
  AuthProvider: ({ children }: { children: React.ReactNode }) => children,
  useAuth: () => ({
    user: { id: '1', username: 'u', role: session.role },
    isAuthenticated: true,
    isLoading: false,
    bootstrapFailed: false,
    logout: vi.fn(),
  }),
}));
vi.mock('next/navigation', () => {
  const router = { replace: session.replace, push: vi.fn() };
  return { usePathname: () => session.pathname, useRouter: () => router };
});
vi.mock('@/lib/permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/permissions')>()),
  usePermissions: () => null,
}));
vi.mock('@/components/providers', () => ({
  useTheme: () => ({ theme: 'light', resolvedTheme: 'light', setTheme: vi.fn(), toggleTheme: vi.fn() }),
}));
vi.mock('@/components/admin/SessionTimeoutWarning', () => ({ SessionTimeoutWarning: () => null }));
vi.mock('@/components/admin/ThemeToggleSwitch', () => ({ ThemeToggleSwitch: () => null }));

function open(role: string, pathname: string): void {
  session.role = role;
  session.pathname = pathname;
  render(<AdminLayout><p>เนื้อหา</p></AdminLayout>);
}

describe('admin pages by role', () => {
  const fetchSpy = vi.fn(async () => Response.json({ count: 3 }));

  beforeEach(() => {
    session.replace.mockClear();
    fetchSpy.mockClear();
    vi.stubGlobal('fetch', fetchSpy);
  });
  afterEach(() => vi.unstubAllGlobals());

  it.each(['/admin/requests', '/admin/requests/7', '/admin/live-chat', '/admin/change-password'])('shows %s to an agent', (pathname) => {
    open('AGENT', pathname);

    expect(screen.getByText('เนื้อหา')).toBeInTheDocument();
    expect(session.replace).not.toHaveBeenCalled();
  });

  it.each([
    ['AGENT', '/admin', '/admin/live-chat'],
    ['AGENT', '/admin/requests/create', '/admin/live-chat'],
    ['AGENT', '/admin/bookings', '/admin/live-chat'],
    ['VIEWER', '/admin/users', '/admin'],
  ])('sends %s from %s to %s', async (role, pathname, home) => {
    open(role, pathname);

    await waitFor(() => expect(session.replace).toHaveBeenCalledWith(home));
    expect(screen.queryByText('เนื้อหา')).not.toBeInTheDocument();
  });

  it('gives an agent a menu of the two pages they work in', () => {
    open('AGENT', '/admin/requests');

    const links = within(screen.getByRole('navigation', { hidden: true })).getAllByRole('link', { hidden: true });
    expect(links.map((link) => link.getAttribute('href'))).toEqual(['/admin/requests', '/admin/live-chat']);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('tells an administrator how many access requests wait', async () => {
    open('ADMIN', '/admin/requests');

    expect(await screen.findByRole('link', { name: 'Access Requests 3', hidden: true })).toBeInTheDocument();
  });
});
