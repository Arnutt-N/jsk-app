import { spawnSync } from 'node:child_process'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { describe, expect, it } from 'vitest'

const TRUNCATE_SCRIPT = path.resolve(__dirname, '../../../scripts/lint_truncated_title_ast.mjs')
const RUN_GATES_SCRIPT = path.resolve(__dirname, '../../../scripts/run-gates.mjs')

function runTruncateFixture(source: string) {
  const dir = mkdtempSync(path.join(tmpdir(), 'jsk-trunc-fixture-'))
  try {
    const file = path.join(dir, 'sample.tsx')
    writeFileSync(file, source, 'utf8')
    return spawnSync(process.execPath, [TRUNCATE_SCRIPT, '--strict', '--target', file], {
      encoding: 'utf8',
      shell: false,
    })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}

describe('UI quality gate scripts', () => {
  it('flags truncated elements in plain className and cn() calls without title', () => {
    const res = runTruncateFixture(`
      import { cn } from '@/lib/utils'
      export function Sample({ extra }: { extra: string }) {
        return (
          <div>
            <span className="truncate">Title</span>
            <span className={cn('truncate', extra)}>Title 2</span>
            <p className={cn('line-clamp-2')}>Body</p>
          </div>
        )
      }
    `)
    expect(res.status).toBe(1)
    expect(res.stderr).toContain('3 truncated element(s) missing title')
  })

  it('passes truncated elements when title prop is present', () => {
    const res = runTruncateFixture(`
      import { cn } from '@/lib/utils'
      export function Sample({ label }: { label: string }) {
        return <span title={label} className={cn('truncate', 'max-w-xs')}>{label}</span>
      }
    `)
    expect(res.status).toBe(0)
  })

  it('marks timed-out gates as INCONCLUSIVE with exit code 2', async () => {
    // Load dynamically because .vercelignore strips scripts/ during Vercel builds.
    const runGatesUrl = pathToFileURL(RUN_GATES_SCRIPT).href
    const { runGate } = (await import(/* @vite-ignore */ runGatesUrl)) as {
      runGate: (
        spec: { name: string; command: string; args: string[] },
        options?: { timeoutMs?: number },
      ) => { status: string; exitCode: number }
    }
    const result = runGate(
      {
        name: 'slow-fixture',
        command: process.execPath,
        args: ['-e', 'setTimeout(() => {}, 5000)'],
      },
      { timeoutMs: 150 },
    )
    expect(result.status).toBe('INCONCLUSIVE')
    expect(result.exitCode).toBe(2)
  })
})
