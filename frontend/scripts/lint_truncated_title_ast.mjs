import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const GATE_NAME = 'lint-truncated-title-ast'
const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_ROOT = path.resolve(__dirname, '..')
const DEFAULT_BASELINE = path.join(__dirname, 'gates-baseline.json')
const TRUNCATE_TOKEN_RE = /^(?:[a-z0-9-]+:)*(?:truncate|line-clamp-\d+)$/
const CLASS_HELPERS = new Set(['cn', 'clsx', 'twMerge'])

function walkSourceFiles(dir, out) {
  if (!existsSync(dir)) return
  for (const entry of readdirSync(dir)) {
    if (entry === '__tests__' || entry === 'node_modules' || entry === '.next') continue
    const full = path.join(dir, entry)
    const stat = statSync(full)
    if (stat.isDirectory()) {
      walkSourceFiles(full, out)
    } else if (entry.endsWith('.tsx') && !entry.includes('.test.')) {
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

function extractClassStrings(node, out) {
  if (!node) return
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
    out.push(node.text)
    return
  }
  if (ts.isTemplateExpression(node)) {
    out.push(node.head.text)
    for (const span of node.templateSpans) {
      extractClassStrings(span.expression, out)
      out.push(span.literal.text)
    }
    return
  }
  if (ts.isJsxExpression(node) || ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isNonNullExpression(node)) {
    extractClassStrings(node.expression, out)
    return
  }
  if (ts.isCallExpression(node)) {
    const callee = node.expression
    if (ts.isIdentifier(callee) && CLASS_HELPERS.has(callee.text)) {
      for (const arg of node.arguments) {
        extractClassStrings(arg, out)
      }
    }
    return
  }
  if (ts.isConditionalExpression(node)) {
    extractClassStrings(node.whenTrue, out)
    extractClassStrings(node.whenFalse, out)
    return
  }
  if (ts.isBinaryExpression(node)) {
    extractClassStrings(node.left, out)
    extractClassStrings(node.right, out)
    return
  }
  if (ts.isArrayLiteralExpression(node)) {
    for (const el of node.elements) {
      extractClassStrings(el, out)
    }
    return
  }
  if (ts.isObjectLiteralExpression(node)) {
    for (const prop of node.properties) {
      if (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) {
        if (ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name)) {
          out.push(prop.name.text)
        }
      }
    }
  }
}

function hasTruncateClass(classAttr) {
  if (!classAttr || !classAttr.initializer) return false
  const strings = []
  extractClassStrings(classAttr.initializer, strings)
  return strings
    .join(' ')
    .split(/\s+/)
    .filter(Boolean)
    .some((token) => TRUNCATE_TOKEN_RE.test(token))
}

function isValidTitleAttribute(attr) {
  if (!attr.initializer) return false
  if (ts.isStringLiteral(attr.initializer)) {
    return attr.initializer.text.trim().length > 0
  }
  if (ts.isJsxExpression(attr.initializer)) {
    const expr = attr.initializer.expression
    if (!expr) return false
    if (ts.isIdentifier(expr) && expr.text === 'undefined') return false
    if (expr.kind === ts.SyntaxKind.FalseKeyword || expr.kind === ts.SyntaxKind.NullKeyword) return false
    if (ts.isStringLiteral(expr) || ts.isNoSubstitutionTemplateLiteral(expr)) {
      return expr.text.trim().length > 0
    }
    return true
  }
  return true
}

function scanFile(filePath) {
  const source = readFileSync(filePath, 'utf8')
  const sf = ts.createSourceFile(filePath, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  let count = 0

  function visit(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      let classAttr = null
      let hasTitle = false
      for (const prop of node.attributes.properties) {
        if (ts.isJsxAttribute(prop) && ts.isIdentifier(prop.name)) {
          if (prop.name.text === 'className') classAttr = prop
          if (prop.name.text === 'title') {
            hasTitle = isValidTitleAttribute(prop)
          }
        }
      }
      if (classAttr && !hasTitle && hasTruncateClass(classAttr)) {
        count += 1
      }
    }
    ts.forEachChild(node, visit)
  }

  visit(sf)
  return count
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
    const count = scanFile(file)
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
    for (const [rel, count] of Object.entries(counts).sort()) {
      violations.push(`${rel}: ${count} truncated element(s) missing title`)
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
