import { describe, expect, it } from 'vitest'

import { TOPIC_OPTIONS } from '@/lib/constants/categories'

import {
  loadTaxonomy,
  parseTaxonomyTable,
  pickCategories,
  topicErrors,
  topicLabel,
  topicsOf,
  type TaxonomyTable,
} from '../taxonomy'

const TABLE: TaxonomyTable = {
  'ให้คำปรึกษากฎหมาย': ['แพ่ง', 'อาญา'],
  'ไกล่เกลี่ย': ['หนี้สิน'],
  'เรื่องทั่วไป': [],
}

describe('parseTaxonomyTable', () => {
  it('accepts a category-to-topics record', () => {
    expect(parseTaxonomyTable(TABLE)).toEqual(TABLE)
  })

  it('rejects empty and misshapen payloads', () => {
    expect(parseTaxonomyTable({})).toBeNull()
    expect(parseTaxonomyTable(null)).toBeNull()
    expect(parseTaxonomyTable({ 'ปรึกษา': 'ก' })).toBeNull()
    expect(parseTaxonomyTable({ 'ปรึกษา': ['ก', 7] })).toBeNull()
  })
})

describe('loadTaxonomy', () => {
  const okFetch = (body: unknown) => async () => ({ ok: true, json: async () => body })

  it('returns the served table when the endpoint exists', async () => {
    await expect(loadTaxonomy({ fetchFn: okFetch(TABLE) })).resolves.toEqual(TABLE)
  })

  it('falls back to TOPIC_OPTIONS when the endpoint is missing or broken', async () => {
    await expect(
      loadTaxonomy({ fetchFn: async () => ({ ok: false, json: async () => null }) }),
    ).resolves.toBe(TOPIC_OPTIONS)
    await expect(loadTaxonomy({ fetchFn: okFetch({}) })).resolves.toBe(TOPIC_OPTIONS)
    await expect(loadTaxonomy({ fetchFn: okFetch({ 'ปรึกษา': [7] }) })).resolves.toBe(TOPIC_OPTIONS)
    await expect(
      loadTaxonomy({
        fetchFn: async () => {
          throw new Error('offline')
        },
      }),
    ).resolves.toBe(TOPIC_OPTIONS)
  })
})

describe('topicsOf and pickCategories', () => {
  it('has no details for a type that is not on the list', () => {
    expect(topicsOf(TABLE, 'ไกล่เกลี่ย')).toEqual(['หนี้สิน'])
    expect(topicsOf(TABLE, '')).toEqual([])
    expect(topicsOf(TABLE, 'ชื่อเก่า')).toEqual([])
  })

  it('keeps the named types only, in the order given', () => {
    const picked = pickCategories(TABLE, ['ไกล่เกลี่ย', 'หมวดที่เพิ่งเพิ่ม'])
    expect(Object.entries(picked)).toEqual([
      ['ไกล่เกลี่ย', ['หนี้สิน']],
      ['หมวดที่เพิ่งเพิ่ม', []],
    ])
  })
})

describe('topicErrors', () => {
  it('asks for a type first, then for a detail of that type', () => {
    expect(topicErrors(TABLE, { category: '', topic: '' })).toEqual({ category: 'กรุณาเลือกหัวข้อ' })
    expect(topicErrors(TABLE, { category: 'ชื่อเก่า', topic: 'แพ่ง' })).toEqual({
      category: 'กรุณาเลือกหัวข้อ',
    })
    expect(topicErrors(TABLE, { category: 'ไกล่เกลี่ย', topic: 'แพ่ง' })).toEqual({
      topic: 'กรุณาเลือกรายละเอียด',
    })
    expect(topicErrors(TABLE, { category: 'ไกล่เกลี่ย', topic: 'หนี้สิน' })).toEqual({})
  })

  it('does not trap the citizen on a type without details', () => {
    expect(topicErrors(TABLE, { category: 'เรื่องทั่วไป', topic: '' })).toEqual({})
  })
})

describe('topicLabel', () => {
  it('joins the type and the detail, or shows the type alone', () => {
    expect(topicLabel('ไกล่เกลี่ย', 'หนี้สิน')).toBe('ไกล่เกลี่ย · หนี้สิน')
    expect(topicLabel('ไกล่เกลี่ย', null)).toBe('ไกล่เกลี่ย')
  })
})
