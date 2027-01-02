import { describe, it, expect } from 'vitest';

import { canOpenPage } from '../nav-access';
import type { MyPermissions } from '../permissions';

describe('canOpenPage', () => {
  const grants = (role: string, capabilities: Record<string, boolean>): MyPermissions => ({
    role,
    can_assign: false,
    can_self_assign: false,
    can_edit_permissions: false,
    can_revert_approval: false,
    can_edit_request_details: false,
    capabilities,
  });

  it('uses the role list until the rights have loaded', () => {
    expect(canOpenPage('/admin/requests/create', 'ADMIN', null)).toBe(true);
    expect(canOpenPage('/admin/requests/create', 'DIRECTOR', null)).toBe(false);
  });

  it('follows the rights set in Settings once they have loaded', () => {
    const key = 'access_admin_endpoints';
    expect(canOpenPage('/admin/requests/create', 'ADMIN', grants('ADMIN', { [key]: false }))).toBe(false);
    expect(canOpenPage('/admin/requests/create', 'DIRECTOR', grants('DIRECTOR', { [key]: true }))).toBe(true);
  });

  it('keeps AGENT and VIEWER to their listed pages, where the admin shell keeps them too', () => {
    const everything = { access_admin_endpoints: true, manage_files: true, view_audit_log: true };
    for (const role of ['AGENT', 'VIEWER']) {
      expect(canOpenPage('/admin/files', role, grants(role, everything))).toBe(false);
      expect(canOpenPage('/admin/audit', role, grants(role, everything))).toBe(false);
    }
  });

  it('never offers a page the manifest does not list', () => {
    expect(canOpenPage('/admin/not-a-page', 'SUPER_ADMIN', null)).toBe(false);
  });

  it('treats a right that is missing from the served map as denied', () => {
    expect(canOpenPage('/admin/files', 'ADMIN', grants('ADMIN', {}))).toBe(false);
  });

  it.each(['/admin/rich-menus', '/admin/reply-objects'])(
    'keeps %s open to VIEWER without the write key, because the server serves the page',
    (path) => {
      expect(canOpenPage(path, 'VIEWER', grants('VIEWER', {}))).toBe(true);
    },
  );

  it('hides a page whose reading itself takes a right that VIEWER lost', () => {
    expect(canOpenPage('/admin/reports', 'VIEWER', grants('VIEWER', { view_reports: false }))).toBe(false);
  });

  it.each([undefined, null, 'USER'])('offers nothing to %s', (role) => {
    expect(canOpenPage('/admin', role, null)).toBe(false);
    expect(canOpenPage('/admin/requests', role, null)).toBe(false);
  });
});
