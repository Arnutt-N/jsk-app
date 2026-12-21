import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { ConfirmDialog } from '../ConfirmDialog'
import { ErrorSummary } from '../ErrorSummary'
import { Modal } from '../Modal'

describe('ErrorSummary', () => {
  it('renders nothing when errors list is empty', () => {
    const { container } = render(<ErrorSummary errors={[]} />)
    expect(container.firstChild).toBeNull()
  })

  it('focuses target field on click without mutating location.hash', () => {
    window.location.hash = '#original'
    const scrollIntoView = vi.fn()
    render(
      <div>
        <ErrorSummary
          errors={[
            { fieldId: 'citizen-name', message: 'กรุณากรอกชื่อ-นามสกุล' },
            { fieldId: 'citizen-phone', message: 'กรุณากรอกเบอร์โทรศัพท์' },
          ]}
        />
        <input id="citizen-name" type="text" />
        <input id="citizen-phone" type="text" />
      </div>,
    )

    const alert = screen.getByRole('alert')
    expect(alert).toBeTruthy()
    const input = document.getElementById('citizen-phone') as HTMLInputElement
    input.scrollIntoView = scrollIntoView

    fireEvent.click(screen.getByRole('button', { name: 'กรุณากรอกเบอร์โทรศัพท์' }))

    expect(document.activeElement).toBe(input)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    expect(window.location.hash).toBe('#original')
  })

  it('auto-focuses the first invalid field when autoFocusFirst is true', () => {
    window.location.hash = '#keep-me'
    render(
      <div>
        <input id="first-field" type="text" />
        <ErrorSummary
          autoFocusFirst
          errors={[{ fieldId: 'first-field', message: 'ข้อมูลไม่ครบถ้วน' }]}
        />
      </div>,
    )

    expect(document.activeElement).toBe(document.getElementById('first-field'))
    expect(window.location.hash).toBe('#keep-me')
  })
})

describe('Modal and ConfirmDialog isPending close-lock', () => {
  it('blocks Escape, backdrop click, and close button when Modal isPending is true', () => {
    const onClose = vi.fn()
    render(
      <Modal isOpen isPending onClose={onClose} title="กำลังบันทึก">
        <p>รอสักครู่</p>
      </Modal>,
    )

    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(screen.getByTestId('modal-backdrop'))
    const closeBtn = screen.getByRole('button', { name: 'Close modal' })
    expect(closeBtn).toBeDisabled()
    fireEvent.click(closeBtn)

    expect(onClose).not.toHaveBeenCalled()
  })

  it('blocks Escape, backdrop click, and cancel button when ConfirmDialog isPending is true', () => {
    const onClose = vi.fn()
    const onConfirm = vi.fn()
    render(
      <ConfirmDialog
        isOpen
        isPending
        onClose={onClose}
        onConfirm={onConfirm}
        title="ยืนยันการลบ"
        cancelText="ยกเลิก"
        confirmText="ลบ"
      />,
    )

    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(screen.getByTestId('modal-backdrop'))
    const cancelBtn = screen.getByRole('button', { name: 'ยกเลิก' })
    expect(cancelBtn).toBeDisabled()
    fireEvent.click(cancelBtn)

    expect(onClose).not.toHaveBeenCalled()
  })
})
