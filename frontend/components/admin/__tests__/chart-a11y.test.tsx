import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { ChartDataTable, MissingDaysNotice } from '../ChartDataTable'

describe('ChartDataTable', () => {
  it('renders sr-only accessible table with caption, headers, and matching rows', () => {
    render(
      <ChartDataTable
        caption="ปริมาณแชทรายวัน"
        columns={['วันที่', 'จำนวนแชท']}
        rows={[
          ['2026-12-19', 4],
          ['2026-12-20', 7],
        ]}
      />,
    )

    const table = screen.getByRole('table', { name: 'ปริมาณแชทรายวัน' })
    expect(table.className).toContain('sr-only')
    expect(screen.getAllByRole('columnheader')).toHaveLength(2)
    expect(screen.getAllByRole('row')).toHaveLength(3)
    expect(screen.getByText('2026-12-20')).toBeTruthy()
    expect(screen.getByText('7')).toBeTruthy()
  })
})

describe('MissingDaysNotice', () => {
  it('renders nothing when missingDays is empty', () => {
    const { container } = render(<MissingDaysNotice missingDays={[]} />)
    expect(container.firstChild).toBeNull()
  })

  it('renders Thai status notice with count and dates when days are missing', () => {
    render(<MissingDaysNotice missingDays={['2026-12-19', '2026-12-20']} />)

    const status = screen.getByRole('status')
    expect(status.textContent).toContain('2 วัน')
    expect(status.textContent).toContain('2026-12-19')
    expect(status.textContent).toContain('2026-12-20')
  })
})
