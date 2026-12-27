import { API_BASE } from '@/lib/constants/api'
import { TOPIC_OPTIONS } from '@/lib/constants/categories'

/** Topic type (ประเภทเรื่อง) → the details offered under it. */
export type TaxonomyTable = Record<string, string[]>

export interface TopicChoice {
  category: string
  topic: string
}

const SHARED_TAXONOMY_URL = `${API_BASE}/taxonomy`

interface TaxonomyResponse {
  ok: boolean
  json(): Promise<unknown>
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

export function parseTaxonomyTable(value: unknown): TaxonomyTable | null {
  if (!isRecord(value)) return null
  const keys = Object.keys(value)
  if (keys.length === 0) return null
  const table: TaxonomyTable = {}
  for (const key of keys) {
    const topics: unknown = value[key]
    if (!Array.isArray(topics)) return null
    const names: string[] = []
    for (const topic of topics) {
      if (typeof topic !== 'string') return null
      names.push(topic)
    }
    table[key] = names
  }
  return table
}

export async function loadTaxonomy(
  options: { fetchFn?: (input: string) => Promise<TaxonomyResponse> } = {},
): Promise<TaxonomyTable> {
  const fetchFn = options.fetchFn ?? fetch
  try {
    const res = await fetchFn(SHARED_TAXONOMY_URL)
    if (!res.ok) return TOPIC_OPTIONS
    return parseTaxonomyTable(await res.json()) ?? TOPIC_OPTIONS
  } catch {
    return TOPIC_OPTIONS
  }
}

/** The details under a type; none while no type is chosen or when it left the list. */
export function topicsOf(taxonomy: TaxonomyTable, category: string): string[] {
  return taxonomy[category] ?? []
}

/** Only the named types, in the order given. */
export function pickCategories(
  taxonomy: TaxonomyTable,
  categories: readonly string[],
): TaxonomyTable {
  return Object.fromEntries(categories.map((name) => [name, topicsOf(taxonomy, name)]))
}

/** What is missing from a choice. A type without details needs no detail. */
export function topicErrors(
  taxonomy: TaxonomyTable,
  { category, topic }: TopicChoice,
): { category?: string; topic?: string } {
  if (!taxonomy[category]) return { category: 'กรุณาเลือกหัวข้อ' }
  const topics = topicsOf(taxonomy, category)
  if (topics.length > 0 && !topics.includes(topic)) return { topic: 'กรุณาเลือกรายละเอียด' }
  return {}
}

/** "ประเภท · รายละเอียด", as staff and citizens read a booking. */
export function topicLabel(category: string, topic?: string | null): string {
  return topic ? `${category} · ${topic}` : category
}
