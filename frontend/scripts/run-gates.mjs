import { spawnSync } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_ROOT = path.resolve(__dirname, '..')
const DEFAULT_TIMEOUT_MS = 30_000

function resolvePython() {
  if (process.env.PYTHON) return process.env.PYTHON
  for (const candidate of ['python3', 'python']) {
    const probe = spawnSync(candidate, ['--version'], {
      shell: false,
      stdio: 'ignore',
      timeout: 5_000,
    })
    if (!probe.error && probe.status === 0) return candidate
  }
  return 'python3'
}

export function runGate(spec, options = {}) {
  const cwd = options.cwd ?? FRONTEND_ROOT
  const timeoutMs = options.timeoutMs ?? spec.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const result = spawnSync(spec.command, spec.args, {
    cwd,
    timeout: timeoutMs,
    encoding: 'utf8',
    shell: false,
  })

  if (result.error?.code === 'ETIMEDOUT' || result.signal === 'SIGTERM') {
    return {
      name: spec.name,
      status: 'INCONCLUSIVE',
      exitCode: 2,
      stdout: result.stdout ?? '',
      stderr: result.stderr || `timed out after ${timeoutMs}ms`,
    }
  }
  if (result.error) {
    return {
      name: spec.name,
      status: 'FAIL',
      exitCode: 1,
      stdout: result.stdout ?? '',
      stderr: result.error.message,
    }
  }
  const exitCode = result.status ?? 1
  return {
    name: spec.name,
    status: exitCode === 0 ? 'PASS' : 'FAIL',
    exitCode,
    stdout: result.stdout ?? '',
    stderr: result.stderr ?? '',
  }
}

export function buildGateSpecs(extraArgs = []) {
  const python = resolvePython()
  return [
    { name: 'probe-tailwind', command: process.execPath, args: ['scripts/probe-tailwind.mjs'] },
    { name: 'lint-hardcodes', command: python, args: ['scripts/lint_hardcodes.py', ...extraArgs] },
    { name: 'check-no-emoji', command: python, args: ['scripts/check_no_emoji.py', ...extraArgs] },
    { name: 'lint-native-select', command: python, args: ['scripts/lint_native_select.py', ...extraArgs] },
    { name: 'lint-truncated-title-ast', command: process.execPath, args: ['scripts/lint_truncated_title_ast.mjs', ...extraArgs] },
    { name: 'lint-reduced-motion', command: process.execPath, args: ['scripts/lint_reduced_motion.mjs', ...extraArgs] },
  ]
}

export function runAllGates(options = {}) {
  const extraArgs = options.strict ? ['--strict'] : []
  const specs = options.specs ?? buildGateSpecs(extraArgs)
  const results = specs.map((spec) => runGate(spec, options))
  const passed = results.filter((r) => r.status === 'PASS').length
  const inconclusive = results.some((r) => r.status === 'INCONCLUSIVE')
  const exitCode = inconclusive ? 2 : passed === results.length ? 0 : 1
  return { results, passed, total: results.length, exitCode }
}

function main() {
  const strict = process.argv.includes('--strict')
  const summary = runAllGates({ strict })
  for (const res of summary.results) {
    const out = `${res.stdout}${res.stderr}`.trim()
    if (out) console.log(out)
    else console.log(`[${res.status}] ${res.name}`)
  }
  console.log(`\nUI gates summary: ${summary.passed}/${summary.total} gates passed`)
  process.exit(summary.exitCode)
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main()
}
