import { describe, expect, it } from 'vitest';

import { canSetStatus, REQUEST_STATUS, type RequestStatus } from '../request-status';

const AGENT = { canAssign: false, canRevertApproval: false };
const HEAD = { canAssign: true, canRevertApproval: false };
const ADMIN = { canAssign: true, canRevertApproval: true };

const stepsFrom = (from: RequestStatus, rights: typeof AGENT) =>
  (Object.keys(REQUEST_STATUS) as RequestStatus[]).filter((to) => canSetStatus(from, to, rights));

describe('canSetStatus', () => {
  it('lets an agent send work for approval but not approve it', () => {
    expect(stepsFrom('IN_PROGRESS', AGENT)).toEqual(['IN_PROGRESS', 'AWAITING_APPROVAL', 'REJECTED']);
    expect(stepsFrom('AWAITING_APPROVAL', AGENT)).not.toContain('COMPLETED');
  });

  it('leaves a closed request closed for an agent', () => {
    expect(stepsFrom('COMPLETED', AGENT)).toEqual(['COMPLETED']);
  });

  it('lets a head approve, and skip steps, but not take an approval back', () => {
    expect(stepsFrom('PENDING', HEAD)).toContain('COMPLETED');
    expect(stepsFrom('COMPLETED', HEAD)).not.toContain('IN_PROGRESS');
    expect(stepsFrom('COMPLETED', HEAD)).not.toContain('AWAITING_APPROVAL');
  });

  it('lets an administrator do every step', () => {
    expect(stepsFrom('COMPLETED', ADMIN)).toHaveLength(Object.keys(REQUEST_STATUS).length);
  });
});
