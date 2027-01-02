import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
    can_revert_approval: isSupervisor,
    can_edit_request_details: isAdmin,
    capabilities: {
      access_admin_endpoints: isAdmin,
      access_manager_endpoints: isSupervisor,
      complete_request: true,
      reject_request: true,
      view_audit_log: isAdmin,
    },
  };
}

const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>();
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

async function openTab(name: string): Promise<void> {
  render(<RequestDetailPage />);
  fireEvent.click(await screen.findByRole('tab', { name: new RegExp(name) }));
}

function serveRequest(overrides: Record<string, unknown>): void {
  fetchMock.mockImplementation(async (url) =>
    Response.json(url.includes('/comments') ? [] : { ...REQUEST, ...overrides }));
}

describe('request page for the agent in charge', () => {
  it('offers only the next steps the server accepts', async () => {
    signInAs('AGENT');
    await openTab('จัดการคำร้อง');

    for (const name of ['รออนุมัติ', 'เสร็จสิ้น', 'ปฏิเสธ']) {
      for (const chip of screen.getAllByRole('button', { name })) expect(chip).toBeEnabled();
    }
    expect(screen.getByRole('button', { name: 'รอรับเรื่อง' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'เจ้าหน้าที่ ก' })).toBeDisabled();
  });

  it('does not offer an agent to reopen a closed request', async () => {
    signInAs('AGENT');
    serveRequest({ status: 'COMPLETED' });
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

describe('closing and rejecting a request', () => {
  const sentPatches = () => fetchMock.mock.calls
    .filter(([, init]) => init?.method === 'PATCH')
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);

  it('lets the agent in charge close it after a confirmation', async () => {
    signInAs('AGENT');
    render(<RequestDetailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'ปิดเรื่อง' }));
    expect(sentPatches()).toEqual([]);

    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'ปิดเรื่อง' }));

    await waitFor(() => expect(sentPatches()).toEqual([{ status: 'COMPLETED' }]));
  });

  it('lets the agent close it after sending it for approval', async () => {
    signInAs('AGENT');
    serveRequest({ status: 'AWAITING_APPROVAL' });
    render(<RequestDetailPage />);

    expect(await screen.findByRole('button', { name: 'ปิดเรื่อง' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'อนุมัติ' })).not.toBeInTheDocument();
  });

  it('sends one request when the confirmation is clicked twice', async () => {
    signInAs('AGENT');
    render(<RequestDetailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'ปิดเรื่อง' }));
    const confirm = within(screen.getByRole('dialog')).getByRole('button', { name: 'ปิดเรื่อง' });
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(sentPatches()).toHaveLength(1);
  });

  it('keeps sending for approval as another choice', async () => {
    signInAs('AGENT');
    render(<RequestDetailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'ตัวเลือกเพิ่มเติม' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'ส่งอนุมัติ' }));

    await waitFor(() => expect(sentPatches()).toEqual([{ status: 'AWAITING_APPROVAL' }]));
  });

  it('leaves only sending for approval when the switches ask for a supervisor', async () => {
    signInAs('AGENT');
    Object.assign(session.permissions!.capabilities!, { complete_request: false, reject_request: false });
    render(<RequestDetailPage />);

    expect(await screen.findByRole('button', { name: 'ส่งอนุมัติ' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'ปิดเรื่อง' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'ปฏิเสธ' })).not.toBeInTheDocument();
  });

  it('works as before with a server that does not know the switches yet', async () => {
    signInAs('HEAD');
    session.permissions!.capabilities = {};
    serveRequest({ status: 'AWAITING_APPROVAL' });
    render(<RequestDetailPage />);

    expect(await screen.findByRole('button', { name: 'อนุมัติ' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'ปฏิเสธ' })).toBeEnabled();
  });

  it('does not reject without a reason, and sends the reason', async () => {
    signInAs('AGENT');
    render(<RequestDetailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'ปฏิเสธ' }));
    const confirm = screen.getByRole('button', { name: 'ปฏิเสธคำร้อง' });
    expect(confirm).toBeDisabled();
    fireEvent.change(screen.getByLabelText('เหตุผลการปฏิเสธ'), { target: { value: '   ' } });
    expect(confirm).toBeDisabled();

    fireEvent.change(screen.getByLabelText('เหตุผลการปฏิเสธ'), { target: { value: 'เรื่องซ้ำ' } });
    fireEvent.click(confirm);

    await waitFor(() => expect(sentPatches()).toEqual([{ status: 'REJECTED', reason: 'เรื่องซ้ำ' }]));
  });

  it('asks for the reason in the manage tab too', async () => {
    signInAs('AGENT');
    await openTab('จัดการคำร้อง');
    for (const button of screen.getAllByRole('button', { name: 'ปฏิเสธ' })) fireEvent.click(button);
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'ยกเลิก' }));
    const save = screen.getByRole('button', { name: 'บันทึก' });
    expect(save).toBeDisabled();

    fireEvent.change(screen.getByLabelText(/เหตุผลการปฏิเสธ/), { target: { value: 'ก'.repeat(2001) } });
    expect(save).toBeDisabled();

    fireEvent.change(screen.getByLabelText(/เหตุผลการปฏิเสธ/), { target: { value: 'เรื่องซ้ำ' } });
    fireEvent.click(save);

    await waitFor(() => expect(sentPatches()).toEqual([{ status: 'REJECTED', reason: 'เรื่องซ้ำ' }]));
  });

  it('shows who rejected it, when and why', async () => {
    signInAs('HEAD');
    serveRequest({
      status: 'REJECTED',
      outcome: { by_name: 'เจ้าหน้าที่ ข', at: '2027-01-02T10:00:00+07:00', reason: 'นอกอำนาจหน้าที่' },
    });
    render(<RequestDetailPage />);

    expect(await screen.findByText(/ปฏิเสธโดย เจ้าหน้าที่ ข/)).toBeInTheDocument();
    expect(screen.getByText(/นอกอำนาจหน้าที่/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'เปิดเรื่องใหม่' })).toBeEnabled();
  });

  it('does not offer an agent to reopen a rejected request', async () => {
    signInAs('AGENT');
    serveRequest({ status: 'REJECTED', outcome: null });
    render(<RequestDetailPage />);

    await screen.findByRole('tab', { name: /จัดการคำร้อง/ });
    expect(screen.queryByRole('button', { name: 'เปิดเรื่องใหม่' })).not.toBeInTheDocument();
  });
});
