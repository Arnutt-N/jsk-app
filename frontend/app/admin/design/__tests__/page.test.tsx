import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { DARK_CONTRAST_PAIRS, LIGHT_CONTRAST_PAIRS } from '@/lib/design/contrast-pairs'
import AdminDesignPage from '../page'

describe('/admin/design contrast inspector', () => {
  it('renders all light contrast pairs by default and switches to dark pairs', () => {
    render(<AdminDesignPage />)

    expect(screen.getByRole('heading', { name: /Design Inspector/ })).toBeTruthy()
    expect(screen.getAllByRole('row')).toHaveLength(LIGHT_CONTRAST_PAIRS.length + 1)

    fireEvent.click(screen.getByRole('button', { name: new RegExp(`โหมดมืด \\(${DARK_CONTRAST_PAIRS.length}\\)`) }))
    expect(screen.getAllByRole('row')).toHaveLength(DARK_CONTRAST_PAIRS.length + 1)
  })
})
