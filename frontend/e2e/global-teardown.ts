import { request } from '@playwright/test'
import {
  cleanupIdsWithContext,
  getFixtureLedgerPath,
  readFixtureLedger,
} from './utils/request-fixture'

const API_PATH = process.env.E2E_API_PATH ?? '/api/v1'

export default async function globalTeardown(): Promise<void> {
  const ledgerPath = getFixtureLedgerPath()
  const leftover = readFixtureLedger(ledgerPath)
  if (leftover.length === 0) return

  const baseURL = process.env.BASE_URL ?? 'http://localhost:3000'
  const username = process.env.E2E_ADMIN_USERNAME ?? 'admin'
  const password = process.env.E2E_ADMIN_PASSWORD
  if (!password) {
    console.warn(
      `[e2e global-teardown] ${leftover.length} leftover fixture(s) in ${ledgerPath}, skipping purge because E2E_ADMIN_PASSWORD is unset.`,
    )
    return
  }

  const ctx = await request.newContext({ baseURL })
  try {
    const loginRes = await ctx.post(`${API_PATH}/auth/login`, {
      data: { username, password },
    })
    if (!loginRes.ok()) {
      console.warn(`[e2e global-teardown] login failed (${loginRes.status()}); cannot purge leftover fixtures.`)
      return
    }
    const loginBody = (await loginRes.json()) as { csrf_token?: string }
    const csrf = loginBody.csrf_token
    if (!csrf) {
      console.warn('[e2e global-teardown] login succeeded without csrf_token; cannot purge leftover fixtures.')
      return
    }

    const failed = await cleanupIdsWithContext(
      ctx,
      leftover.map((entry) => entry.id),
      csrf,
      { ledgerPath },
    )
    if (failed.length > 0) {
      console.warn(`[e2e global-teardown] failed to purge fixture ids: ${failed.join(', ')}`)
    }
  } finally {
    await ctx.dispose()
  }
}
