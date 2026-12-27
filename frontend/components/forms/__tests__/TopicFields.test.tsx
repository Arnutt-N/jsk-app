// @vitest-environment jsdom
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'

import type { TaxonomyTable, TopicChoice } from '@/lib/taxonomy'

import { TopicFields } from '../TopicFields'

const TABLE: TaxonomyTable = {
  'ให้คำปรึกษากฎหมาย': ['แพ่ง', 'อาญา'],
  'ไกล่เกลี่ย': ['หนี้สิน'],
  'เรื่องทั่วไป': [],
}

const typeSelect = () => screen.getByRole('combobox', { name: 'เรื่องที่ขอรับความช่วยเหลือ' })
const detailSelect = () => screen.queryByRole('combobox', { name: 'รายละเอียดเรื่อง' })

function Form({
  start = { category: '', topic: '' },
  onChange = () => {},
}: {
  start?: TopicChoice
  onChange?: (next: TopicChoice) => void
}) {
  const [value, setValue] = useState(start)
  return (
    <TopicFields
      taxonomy={TABLE}
      value={value}
      onChange={(next) => {
        onChange(next)
        setValue(next)
      }}
    />
  )
}

describe('TopicFields', () => {
  it('lists the shared types and shows the detail once a type is chosen', async () => {
    render(<Form />)
    expect(within(typeSelect()).getAllByRole('option').map((o) => o.textContent)).toEqual([
      '-- เลือกหัวข้อ --',
      ...Object.keys(TABLE),
    ])
    expect(detailSelect()).not.toBeInTheDocument()

    await userEvent.selectOptions(typeSelect(), 'ให้คำปรึกษากฎหมาย')
    expect(within(detailSelect()!).getByRole('option', { name: 'อาญา' })).toBeInTheDocument()
  })

  it('drops the detail when the type changes', async () => {
    const onChange = vi.fn()
    render(<Form start={{ category: 'ให้คำปรึกษากฎหมาย', topic: 'แพ่ง' }} onChange={onChange} />)
    await userEvent.selectOptions(typeSelect(), 'ไกล่เกลี่ย')
    expect(onChange).toHaveBeenCalledWith({ category: 'ไกล่เกลี่ย', topic: '' })
  })

  it('asks for no detail when the type has none, or has left the list', () => {
    const { unmount } = render(<Form start={{ category: 'เรื่องทั่วไป', topic: '' }} />)
    expect(detailSelect()).not.toBeInTheDocument()
    unmount()

    render(<Form start={{ category: 'ชื่อเก่า', topic: 'แพ่ง' }} />)
    expect(detailSelect()).not.toBeInTheDocument()
  })

  it('shows what is missing next to its field', () => {
    render(
      <TopicFields
        taxonomy={TABLE}
        value={{ category: 'ไกล่เกลี่ย', topic: '' }}
        onChange={() => {}}
        errors={{ topic: 'กรุณาเลือกรายละเอียด' }}
      />,
    )
    expect(screen.getByText('กรุณาเลือกรายละเอียด')).toBeInTheDocument()
    expect(detailSelect()).toHaveAttribute('aria-invalid', 'true')
    expect(typeSelect()).not.toHaveAttribute('aria-invalid')
  })
})
