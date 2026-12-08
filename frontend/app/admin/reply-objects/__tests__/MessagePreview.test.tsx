import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';
import { MessagePreview } from '../_components/preview/MessagePreview';

describe('MessagePreview', () => {
  it('renders a flex bubble for object_type=flex', () => {
    const payload = {
      type: 'bubble',
      body: { type: 'box', layout: 'vertical', contents: [{ type: 'text', text: 'Flex hi' }] },
    };
    render(<MessagePreview objectType="flex" payload={payload} />);
    expect(screen.getByTestId('flex-bubble')).toBeInTheDocument();
    expect(screen.getByText('Flex hi')).toBeInTheDocument();
  });

  it('renders a template via the template renderer for object_type=template', () => {
    const payload = {
      template: { type: 'buttons', text: 'ทำอะไรดี', actions: [{ type: 'message', label: 'เริ่ม' }] },
    };
    render(<MessagePreview objectType="template" payload={payload} />);
    expect(screen.getByTestId('template-buttons')).toBeInTheDocument();
    expect(screen.getByText('เริ่ม')).toBeInTheDocument();
  });

  it('renders a chat bubble for text_v2', () => {
    render(<MessagePreview objectType="text_v2" payload={{ text: 'สวัสดีครับ' }} />);
    expect(screen.getByTestId('chat-bubble')).toBeInTheDocument();
    expect(screen.getByText('สวัสดีครับ')).toBeInTheDocument();
  });

  it('renders quick-reply chips from payload.quickReply', () => {
    const payload = {
      text: 'เลือกเมนู',
      quickReply: {
        items: [
          { type: 'action', action: { type: 'message', label: 'ดูคำร้อง' } },
          { type: 'action', action: { type: 'message', label: 'ส่งใหม่' } },
        ],
      },
    };
    render(<MessagePreview objectType="text_v2" payload={payload} />);
    expect(screen.getByTestId('quick-reply-chips')).toBeInTheDocument();
    expect(screen.getByText('ดูคำร้อง')).toBeInTheDocument();
    expect(screen.getByText('ส่งใหม่')).toBeInTheDocument();
  });

  it('does not crash on an empty / partial payload', () => {
    render(<MessagePreview objectType="template" payload={{}} />);
    expect(screen.getByTestId('message-preview')).toBeInTheDocument();
    // template with no content degrades to a placeholder, never throws
    expect(screen.getByTestId('template-placeholder')).toBeInTheDocument();
  });

  it('renders the quick-reply icon for an item that carries imageUrl', () => {
    const payload = {
      text: 'เลือกเมนู',
      quickReply: {
        items: [
          { type: 'action', imageUrl: 'https://cdn.example/icon.png', action: { type: 'message', label: 'ดูคำร้อง' } },
          { type: 'action', action: { type: 'message', label: 'ส่งใหม่' } },
        ],
      },
    };
    render(<MessagePreview objectType="text_v2" payload={payload} />);

    const icon = screen.getByTestId('quick-reply-image');
    expect(icon).toHaveAttribute('src', 'https://cdn.example/icon.png');
    // Only the item that declared an image gets one.
    expect(screen.getAllByTestId('quick-reply-image')).toHaveLength(1);
  });

  it('refuses to render an unsafe quick-reply imageUrl', () => {
    const payload = {
      text: 'เลือกเมนู',
      quickReply: {
        items: [
          { type: 'action', imageUrl: 'javascript:alert(1)', action: { type: 'message', label: 'ดูคำร้อง' } },
        ],
      },
    };
    render(<MessagePreview objectType="text_v2" payload={payload} />);

    expect(screen.getByText('ดูคำร้อง')).toBeInTheDocument();
    expect(screen.queryByTestId('quick-reply-image')).not.toBeInTheDocument();
  });

  it('ignores a non-string imageUrl from a malformed payload', () => {
    // The payload is admin JSON cast to QuickReplyItem, so imageUrl is only a
    // string by intent. new URL() would stringify 123 into a relative path.
    const payload = {
      text: 'เลือกเมนู',
      quickReply: { items: [{ type: 'action', imageUrl: 123, action: { type: 'message', label: 'ดูคำร้อง' } }] },
    };
    render(<MessagePreview objectType="text_v2" payload={payload} />);

    expect(screen.getByText('ดูคำร้อง')).toBeInTheDocument();
    expect(screen.queryByTestId('quick-reply-image')).not.toBeInTheDocument();
  });
});
