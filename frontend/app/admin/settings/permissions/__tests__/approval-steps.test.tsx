import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { PERMISSION_REGISTRY } from '@/lib/constants/permission-modules';
import PermissionSettingsPage from '../page';

const ALL_STAFF = ['SUPER_ADMIN', 'ADMIN', 'DIRECTOR', 'HEAD', 'AGENT'];
const SUPERVISORS = ALL_STAFF.slice(0, 4);
const session = vi.hoisted(() => ({ canEdit: true }));

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ isAuthenticated: true }) }));
vi.mock('@/lib/permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/permissions')>()),
  usePermissions: () => ({ can_edit_permissions: session.canEdit }),
}));

const rule = (key: string, allowed_roles: string[]) => ({ key, allowed_roles, description: null });
const RULES = [
  rule('complete_request', ALL_STAFF),
  rule('reject_request', ALL_STAFF),
  rule('revert_approval', SUPERVISORS),
];

const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>();

function serve(rules = RULES, registry = [...PERMISSION_REGISTRY]): void {
  fetchMock.mockImplementation(async (_url, init) => {
    const saved = init?.body ? JSON.parse(String(init.body)).updates : rules;
    return Response.json({ rules: saved, registry });
  });
}

const savedRoles = (key: string): string[] => {
  const call = fetchMock.mock.calls.find(([, init]) => init?.method === 'PATCH');
  const { updates } = JSON.parse(String(call?.[1]?.body)) as { updates: typeof RULES };
  return updates.find((r) => r.key === key)?.allowed_roles ?? [];
};

beforeEach(() => {
  session.canEdit = true;
  fetchMock.mockReset();
  serve();
  vi.stubGlobal('fetch', fetchMock);
});

describe('steps that need a head or director', () => {
  it('shows which steps need one now', async () => {
    render(<PermissionSettingsPage />);

    expect(await screen.findByRole('switch', { name: 'ปิดเรื่อง' })).not.toBeChecked();
    expect(screen.getByRole('switch', { name: 'ปฏิเสธเรื่อง' })).not.toBeChecked();
    expect(screen.getByRole('switch', { name: 'เปิดเรื่องที่จบแล้วขึ้นมาใหม่' })).toBeChecked();
  });

  it('takes the step from agents only, and saves it', async () => {
    render(<PermissionSettingsPage />);
    fireEvent.click(await screen.findByRole('switch', { name: 'ปิดเรื่อง' }));
    expect(screen.getByRole('switch', { name: 'ปิดเรื่อง' })).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: 'บันทึก' }));

    await waitFor(() => expect(savedRoles('complete_request')).toEqual(SUPERVISORS));
    expect(savedRoles('reject_request')).toEqual(ALL_STAFF);
  });

  it('gives the step back to agents', async () => {
    serve([rule('complete_request', SUPERVISORS), ...RULES.slice(1)]);
    render(<PermissionSettingsPage />);
    fireEvent.click(await screen.findByRole('switch', { name: 'ปิดเรื่อง' }));
    fireEvent.click(screen.getByRole('button', { name: 'บันทึก' }));

    await waitFor(() => expect(savedRoles('complete_request')).toEqual(ALL_STAFF));
  });

  it('is read-only without the right to edit', async () => {
    session.canEdit = false;
    render(<PermissionSettingsPage />);

    expect(await screen.findByRole('switch', { name: 'ปิดเรื่อง' })).toBeDisabled();
  });

  it('leaves out a step the server does not know yet', async () => {
    serve(RULES.slice(2), PERMISSION_REGISTRY.filter((m) => !/^(complete|reject)_request$/.test(m.key)));
    render(<PermissionSettingsPage />);

    expect(await screen.findByRole('switch', { name: 'เปิดเรื่องที่จบแล้วขึ้นมาใหม่' })).toBeInTheDocument();
    expect(screen.queryByRole('switch', { name: 'ปิดเรื่อง' })).not.toBeInTheDocument();
  });
});
