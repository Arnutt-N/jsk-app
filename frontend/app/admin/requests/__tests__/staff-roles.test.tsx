import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { MyPermissions } from '@/lib/permissions';
import RequestDetailPage from '../[id]/page';
import AdminRequestList from '../page';

const AGENT_ID = 7;
const session = vi.hoisted(() => ({
  role: 'ADMIN',
  permissions: null as MyPermissions | null,
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { id: '7', role: session.role } }),
}));
vi.mock('@/lib/permissions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/permissions')>()),
  usePermissions: () => session.permissions,
}));
vi.mock('next/navigation', () => ({ useParams: () => ({ id: '41' }) }));
vi.mock('@/components/ui/Toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock('@/components/ui/CalendarPickerTH', () => ({ default: () => null }));

const REQUEST = {
  id: 41,
  firstname: 'สมชาย',
  lastname: 'ใจดี',
  topic_category: 'กองทุนยุติธรรม',
  topic_subcategory: '',
  status: 'IN_PROGRESS',
  priority: 'MEDIUM',
  agency: '',
  province: '',
  district: '',
  created_at: '2026-12-30T09:00:00+07:00',
  attachments: [],
  assigned_agent_id: AGENT_ID,
  assignee_name: 'เจ้าหน้าที่ ก',
};

function signInAs(role: string): void {
  const isAdmin = role === 'ADMIN';
  const isSupervisor = isAdmin || role === 'DIRECTOR' || role === 'HEAD';
  session.role = role;
  session.permissions = {
    role,
    can_assign: isSupervisor,
    can_self_assign: isSupervisor,
    can_edit_permissions: isAdmin,
    can_revert_approval: isAdmin,
    can_edit_request_details: isAdmin,
    capabilities: {
      access_admin_endpoints: isAdmin,
      access_manager_endpoints: isSupervisor,
      view_audit_log: isAdmin,
    },
  };
}

const fetchMock = vi.fn<(url: string) => Promise<Response>>();
const calledAuditLog = () => fetchMock.mock.calls.some(([url]) => url.includes('/admin/audit/logs'));

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url) => {
    if (url.includes('/comments')) return Response.json([]);
    if (url.includes('/admin/audit/logs')) return Response.json({ logs: [] });
    return Response.json(url.includes('/admin/requests/41') ? REQUEST : [REQUEST]);
  });
  vi.stubGlobal('fetch', fetchMock);
});

describe('request list by role', () => {
  it('gives an administrator the create and delete buttons', async () => {
    signInAs('ADMIN');
    render(<AdminRequestList />);
    await screen.findByText('สมชาย ใจดี');

    expect(screen.getByRole('link', { name: /สร้างคำร้อง/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'ลบ' })).toBeInTheDocument();
  });

  it.each(['DIRECTOR', 'HEAD', 'AGENT'])('leaves them out for %s, whose request the server refuses', async (role) => {
    signInAs(role);
    render(<AdminRequestList />);
    await screen.findByText('สมชาย ใจดี');

    expect(screen.queryByRole('link', { name: /สร้างคำร้อง/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'ลบ' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'แก้ไข' })).toBeInTheDocument();
  });

  it('tells an agent that the list holds only their own requests', async () => {
    signInAs('AGENT');
    render(<AdminRequestList />);

    expect(await screen.findByText('แสดงเฉพาะคำร้องที่มอบหมายให้คุณ')).toBeInTheDocument();
  });
});

describe('request page for the agent in charge', () => {
  async function openTab(name: string): Promise<void> {
    render(<RequestDetailPage />);
    fireEvent.click(await screen.findByRole('tab', { name: new RegExp(name) }));
  }

  it('offers only the next steps the server accepts', async () => {
    signInAs('AGENT');
    await openTab('จัดการคำร้อง');

    const isDisabled = (name: string) => screen.getAllByRole<HTMLButtonElement>('button', { name })
      .some((button) => button.disabled);
    expect(isDisabled('รออนุมัติ')).toBe(false);
    expect(isDisabled('เสร็จสิ้น')).toBe(true);
    expect(isDisabled('เจ้าหน้าที่ ก')).toBe(true);
  });

  it.each(['AGENT', 'HEAD'])('does not offer %s to reopen a closed request', async (role) => {
    signInAs(role);
    fetchMock.mockImplementation(async (url) =>
      Response.json(url.includes('/comments') ? [] : { ...REQUEST, status: 'COMPLETED' }));
    await openTab('จัดการคำร้อง');

    for (const name of ['กำลังดำเนินการ', 'รออนุมัติ']) {
      for (const chip of screen.getAllByRole('button', { name })) expect(chip).toBeDisabled();
    }
  });

  it('lets a supervisor close and reassign the request', async () => {
    signInAs('HEAD');
    await openTab('จัดการคำร้อง');

    expect(screen.getByRole('button', { name: 'เสร็จสิ้น' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'เจ้าหน้าที่ ก' })).toBeEnabled();
  });

  it('does not ask for the edit history without the right to read it', async () => {
    signInAs('AGENT');
    await openTab('การดำเนินงาน');

    expect(screen.getByLabelText('เพิ่มความเห็นหรือบันทึกการดำเนินงาน')).toBeInTheDocument();
    expect(calledAuditLog()).toBe(false);
    expect(screen.queryByText('โหลดประวัติการแก้ไขไม่สำเร็จ')).not.toBeInTheDocument();
  });

  it('still loads the edit history for an administrator', async () => {
    signInAs('ADMIN');
    await openTab('การดำเนินงาน');

    await waitFor(() => expect(calledAuditLog()).toBe(true));
  });

  it('says so when the request is assigned to somebody else', async () => {
    signInAs('AGENT');
    fetchMock.mockImplementation(async () => Response.json({ detail: 'x' }, { status: 403 }));
    render(<RequestDetailPage />);

    expect(await screen.findByText('คุณเปิดคำร้องนี้ไม่ได้')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'ลองใหม่' })).not.toBeInTheDocument();
  });
});
