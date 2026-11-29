import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import type { APIRequestContext, Page } from '@playwright/test';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  captureCsrf,
  cleanupIdsWithContext,
  cleanupRequestFixtures,
  createRequestFixture,
  readFixtureLedger,
} from '../../e2e/utils/request-fixture';

function makeFakePage(
  postImpl: (url: string, opts: unknown) => Promise<{ ok: () => boolean; status: () => number; json: () => Promise<unknown> }>,
  deleteImpl: (url: string, opts: unknown) => Promise<{ ok: () => boolean; status: () => number }>,
) {
  const listeners = new Map<string, Array<(res: unknown) => void>>();
  const page = {
    on(event: string, fn: (res: unknown) => void) {
      const list = listeners.get(event) ?? [];
      list.push(fn);
      listeners.set(event, list);
    },
    emitResponse(url: string, body: unknown) {
      for (const fn of listeners.get('response') ?? []) {
        fn({
          url: () => url,
          json: async () => body,
        });
      }
    },
    request: {
      post: postImpl,
      delete: deleteImpl,
    } as unknown as APIRequestContext,
  };
  return page as unknown as Page & { emitResponse: (url: string, body: unknown) => void };
}

describe('E2E request fixture ledger and transient cleanup retries (#15)', () => {
  const tempDirs: string[] = [];

  afterEach(() => {
    while (tempDirs.length > 0) {
      const dir = tempDirs.pop()!;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('persists created rows to the ledger, retries transient 5xx deletes, and removes cleaned entries', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'jsk-e2e-ledger-'));
    tempDirs.push(tmpDir);
    const ledgerPath = path.join(tmpDir, 'fixtures-run1.json');

    let deleteCalls = 0;
    const page = makeFakePage(
      async () => ({
        ok: () => true,
        status: () => 201,
        json: async () => ({ id: 501 }),
      }),
      async () => {
        deleteCalls += 1;
        if (deleteCalls === 1) {
          return { ok: () => false, status: () => 502 };
        }
        return { ok: () => true, status: () => 204 };
      },
    );

    captureCsrf(page);
    page.emitResponse('/api/v1/auth/login', { csrf_token: 'csrf-test-1' });
    await new Promise((resolve) => setTimeout(resolve, 0));

    const id = await createRequestFixture(page, 'LedgerCase', {}, { ledgerPath });
    expect(id).toBe(501);
    expect(readFixtureLedger(ledgerPath).map((e) => e.id)).toEqual([501]);

    const failed = await cleanupRequestFixtures(page, {
      ledgerPath,
      maxAttempts: 3,
      retryBaseMs: 0,
    });
    expect(failed).toEqual([]);
    expect(deleteCalls).toBe(2);
    expect(readFixtureLedger(ledgerPath)).toEqual([]);
  });

  it('keeps permanently failing deletes in the ledger so global teardown can purge leftovers later', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'jsk-e2e-teardown-'));
    tempDirs.push(tmpDir);
    const ledgerPath = path.join(tmpDir, 'fixtures-run2.json');

    const page = makeFakePage(
      async () => ({
        ok: () => true,
        status: () => 201,
        json: async () => ({ id: 777 }),
      }),
      async () => ({ ok: () => false, status: () => 503 }),
    );

    captureCsrf(page);
    page.emitResponse('/api/v1/auth/login', { csrf_token: 'csrf-test-2' });
    await new Promise((resolve) => setTimeout(resolve, 0));
    await createRequestFixture(page, 'CrashCase', {}, { ledgerPath });

    const firstFailed = await cleanupRequestFixtures(page, {
      ledgerPath,
      maxAttempts: 2,
      retryBaseMs: 0,
    });
    expect(firstFailed).toEqual([777]);
    expect(readFixtureLedger(ledgerPath).map((e) => e.id)).toEqual([777]);

    const teardownDelete = vi.fn(async () => ({ ok: () => true, status: () => 204 }));
    const teardownFailed = await cleanupIdsWithContext(
      { delete: teardownDelete } as unknown as APIRequestContext,
      readFixtureLedger(ledgerPath).map((e) => e.id),
      'csrf-teardown',
      { ledgerPath, retryBaseMs: 0 },
    );
    expect(teardownFailed).toEqual([]);
    expect(teardownDelete).toHaveBeenCalledTimes(1);
    expect(readFixtureLedger(ledgerPath)).toEqual([]);
  });
});
