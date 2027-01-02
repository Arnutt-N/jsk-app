import { describe, expect, it } from 'vitest';

import { canSetStatus, REQUEST_STATUS, type RequestStatus, type StatusRights } from '../request-status';

const AGENT: StatusRights = { canAssign: false, canComplete: true, canReject: true, canReopen: false };
const AGENT_NEEDS_HEAD: StatusRights = { ...AGENT, canComplete: false, canReject: false };
const HEAD: StatusRights = { canAssign: true, canComplete: true, canReject: true, canReopen: true };

const stepsFrom = (from: RequestStatus, rights: StatusRights) =>
  (Object.keys(REQUEST_STATUS) as RequestStatus[]).filter((to) => canSetStatus(from, to, rights));

describe('canSetStatus', () => {
  it('lets an agent close, reject or send for approval', () => {
    expect(stepsFrom('IN_PROGRESS', AGENT)).toEqual(['IN_PROGRESS', 'AWAITING_APPROVAL', 'COMPLETED', 'REJECTED']);
  });

  it('keeps an agent in order: no closing before the work starts', () => {
    expect(stepsFrom('PENDING', AGENT)).toEqual(['PENDING', 'ACKNOWLEDGED', 'REJECTED']);
  });

  it('leaves only approval when the switches ask for a supervisor', () => {
    expect(stepsFrom('IN_PROGRESS', AGENT_NEEDS_HEAD)).toEqual(['IN_PROGRESS', 'AWAITING_APPROVAL']);
  });

  it.each(['COMPLETED', 'REJECTED'] as const)('leaves a %s request as it is for an agent', (status) => {
    expect(stepsFrom(status, AGENT)).toEqual([status]);
  });

  it('lets a head do every step, and skip steps', () => {
    for (const from of Object.keys(REQUEST_STATUS) as RequestStatus[]) {
      expect(stepsFrom(from, HEAD)).toHaveLength(Object.keys(REQUEST_STATUS).length);
    }
  });

  it('holds a head back where reopening was taken away', () => {
    expect(stepsFrom('REJECTED', { ...HEAD, canReopen: false })).toEqual(['COMPLETED', 'REJECTED']);
  });
});
