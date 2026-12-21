import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const GATE_NAME = 'lint-reduced-motion'
const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_ROOT = path.resolve(__dirname, '..')
const DEFAULT_BASELINE = path.join(__dirname, 'gates-baseline.json')
const MOTION_MODULES = new Set(['motion', 'motion/react'])

function walkSourceFiles(dir, out) {
  if (!existsSync(dir)) return
  for (const entry of readdirSync(dir)) {
    if (entry === '__tests__' || entry === 'node_modules' || entry === '.next') continue
    const full = path.join(dir, entry)
    const stat = statSync(full)
    if (stat.isDirectory()) {
      walkSourceFiles(full, out)
    } else if ((entry.endsWith('.ts') || entry.endsWith('.tsx')) && !entry.includes('.test.')) {
      out.push(full)
    }
  }
}

function collectFiles(target) {
  if (target) {
    const resolved = path.resolve(target)
    if (!existsSync(resolved)) return []
    if (statSync(resolved).isFile()) return [resolved]
    const out = []
    walkSourceFiles(resolved, out)
    return out.sort()
  }
  const out = []
  walkSourceFiles(path.join(FRONTEND_ROOT, 'app'), out)
  walkSourceFiles(path.join(FRONTEND_ROOT, 'components'), out)
  return out.sort()
}

function relKey(filePath) {
  const rel = path.relative(FRONTEND_ROOT, path.resolve(filePath))
  if (rel.startsWith('..') || path.isAbsolute(rel)) {
    return filePath.split(path.sep).join('/')
  }
  return rel.split(path.sep).join('/')
}

function missingReducedMotion(filePath) {
  const source = readFileSync(filePath, 'utf8')
  const kind = filePath.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS
  const sf = ts.createSourceFile(filePath, source, ts.ScriptTarget.Latest, true, kind)
  let importsMotion = false
  let usesReducedMotion = false

  function visit(node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      if (MOTION_MODULES.has(node.moduleSpecifier.text)) {
        importsMotion = true
      }
    }
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'useReducedMotion') {
      usesReducedMotion = true
    }
    ts.forEachChild(node, visit)
  }

  visit(sf)
  return importsMotion && !usesReducedMotion ? 1 : 0
}

function parseArgs(argv) {
  const opts = { strict: false, json: false, target: null, baseline: DEFAULT_BASELINE }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--strict') opts.strict = true
    else if (arg === '--json') opts.json = true
    else if (arg === '--target' && argv[i + 1]) { opts.target = argv[i + 1]; i += 1 }
    else if (arg === '--baseline' && argv[i + 1]) { opts.baseline = path.resolve(argv[i + 1]); i += 1 }
  }
  return opts
}

function main() {
  const opts = parseArgs(process.argv.slice(2))
  const counts = {}
  let total = 0
  for (const file of collectFiles(opts.target)) {
    const count = missingReducedMotion(file)
    if (count > 0) {
      counts[relKey(file)] = count
      total += count
    }
  }

  if (opts.json) {
    console.log(JSON.stringify({ gate: GATE_NAME, files: counts, total }))
    return
  }

  const violations = []
  if (opts.strict) {
    for (const rel of Object.keys(counts).sort()) {
      violations.push(`${rel}: imports motion without useReducedMotion`)
    }
  } else {
    const baseline = JSON.parse(readFileSync(opts.baseline, 'utf8'))
    const allowed = baseline[GATE_NAME] || {}
    for (const [rel, count] of Object.entries(counts).sort()) {
      const limit = Number(allowed[rel] ?? 0)
      if (count > limit) {
        violations.push(`${rel}: ${count} (baseline ${limit})`)
      }
    }
  }

  if (violations.length > 0) {
    console.error(`[FAIL] ${GATE_NAME}: ${violations.length} regression(s)`)
    for (const v of violations) console.error(`  - ${v}`)
    process.exit(1)
  }
  console.log(`[PASS] ${GATE_NAME} (${opts.strict ? 'strict' : 'baseline'}, total=${total})`)
}

main()
