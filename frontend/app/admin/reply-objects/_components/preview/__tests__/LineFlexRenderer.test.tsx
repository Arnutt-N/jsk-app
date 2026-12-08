import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';
import { LineFlexRenderer } from '../LineFlexRenderer';
import type { FlexBubble, FlexCarousel } from '@/lib/line/message-types';

describe('LineFlexRenderer', () => {
  it('renders a bubble with text and button from body', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      body: {
        type: 'box',
        layout: 'vertical',
        contents: [
          { type: 'text', text: 'Hello LINE', weight: 'bold', size: 'lg' },
          { type: 'button', style: 'primary', action: { type: 'message', label: 'Tap me', text: 'hi' } },
        ],
      },
    };
    render(<LineFlexRenderer container={bubble} />);

    expect(screen.getByTestId('flex-bubble')).toBeInTheDocument();
    expect(screen.getByText('Hello LINE')).toBeInTheDocument();
    expect(screen.getByText('Tap me')).toBeInTheDocument();
  });

  it('paints a primary button in the JSK brand accent when the payload sets none', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      body: {
        type: 'box',
        layout: 'vertical',
        contents: [
          { type: 'button', style: 'primary', action: { type: 'message', label: 'Submit', text: 'go' } },
        ],
      },
    };
    render(<LineFlexRenderer container={bubble} />);

    expect(screen.getByTestId('flex-button').style.background).toBe('rgb(29, 79, 215)');
  });

  it('renders a carousel as N bubble columns', () => {
    const mkBubble = (label: string): FlexBubble => ({
      type: 'bubble',
      body: { type: 'box', layout: 'vertical', contents: [{ type: 'text', text: label }] },
    });
    const carousel: FlexCarousel = {
      type: 'carousel',
      contents: [mkBubble('A'), mkBubble('B'), mkBubble('C')],
    };
    render(<LineFlexRenderer container={carousel} />);

    expect(screen.getByTestId('flex-carousel')).toBeInTheDocument();
    expect(screen.getAllByTestId('flex-bubble')).toHaveLength(3);
  });

  it('renders nested boxes recursively', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      body: {
        type: 'box',
        layout: 'vertical',
        contents: [
          {
            type: 'box',
            layout: 'horizontal',
            contents: [
              { type: 'text', text: 'left' },
              { type: 'text', text: 'right' },
            ],
          },
        ],
      },
    };
    render(<LineFlexRenderer container={bubble} />);
    expect(screen.getByText('left')).toBeInTheDocument();
    expect(screen.getByText('right')).toBeInTheDocument();
    // outer body box + inner horizontal box = at least 2 boxes
    expect(screen.getAllByTestId('flex-box').length).toBeGreaterThanOrEqual(2);
  });

  it('shows a placeholder for an image node without url instead of throwing', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      hero: { type: 'image' }, // no url
    };
    render(<LineFlexRenderer container={bubble} />);
    expect(screen.getAllByTestId('flex-placeholder').length).toBeGreaterThanOrEqual(1);
  });

  it('does not crash on a null / invalid container', () => {
    const { rerender } = render(<LineFlexRenderer container={null} />);
    expect(screen.getByTestId('flex-placeholder')).toBeInTheDocument();

    // partial garbage payload cast through unknown — renderer must guard it
    rerender(<LineFlexRenderer container={{} as unknown as FlexBubble} />);
    expect(screen.getByTestId('flex-placeholder')).toBeInTheDocument();
  });

  it('renders an empty carousel as a placeholder', () => {
    render(<LineFlexRenderer container={{ type: 'carousel', contents: [] }} />);
    expect(screen.getByTestId('flex-placeholder')).toBeInTheDocument();
  });

  it('blocks unsafe image URLs (javascript:) with a placeholder instead of an img', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      hero: { type: 'image', url: 'javascript:alert(1)' },
    };
    render(<LineFlexRenderer container={bubble} />);
    expect(screen.queryByTestId('flex-image')).not.toBeInTheDocument();
    expect(screen.getByTestId('flex-placeholder')).toBeInTheDocument();
  });

  it('applies an image aspectRatio so the hero keeps the authored crop', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      hero: { type: 'image', url: 'https://cdn.example/hero.jpg', aspectRatio: '20:13' },
    };
    render(<LineFlexRenderer container={bubble} />);

    // "20:13" becomes the CSS `aspect-ratio: 20 / 13` property.
    expect(screen.getByTestId('flex-image').style.aspectRatio).toBe('20 / 13');
  });

  it('ignores a malformed aspectRatio instead of emitting invalid CSS', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      hero: { type: 'image', url: 'https://cdn.example/hero.jpg', aspectRatio: 'wide' },
    };
    render(<LineFlexRenderer container={bubble} />);
    expect(screen.getByTestId('flex-image').style.aspectRatio).toBe('');
  });

  it.each(['0:13', '13:0', '-1:2', '1.5:1', '20:13:1', ':13', '20:', 'a:b', ''])(
    'treats aspectRatio %j as absent',
    (ratio) => {
      const bubble: FlexBubble = {
        type: 'bubble',
        hero: { type: 'image', url: 'https://cdn.example/hero.jpg', aspectRatio: ratio },
      };
      render(<LineFlexRenderer container={bubble} />);
      expect(screen.getByTestId('flex-image').style.aspectRatio).toBe('');
    },
  );

  it('survives a non-string aspectRatio from an in-progress payload', () => {
    const bubble = {
      type: 'bubble',
      hero: { type: 'image', url: 'https://cdn.example/hero.jpg', aspectRatio: 20 },
    } as unknown as FlexBubble;

    expect(() => render(<LineFlexRenderer container={bubble} />)).not.toThrow();
    expect(screen.getByTestId('flex-image').style.aspectRatio).toBe('');
  });

  it('pads a box on the start and end sides when authored', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      body: {
        type: 'box',
        layout: 'vertical',
        paddingStart: 'xl',
        paddingEnd: 'sm',
        contents: [{ type: 'text', text: 'padded' }],
      },
    };
    render(<LineFlexRenderer container={bubble} />);

    const box = screen.getByTestId('flex-box').style;
    expect(box.paddingLeft).toBe('16px');   // xl
    expect(box.paddingRight).toBe('4px');   // sm
  });

  it('paints the bubble body colour from styles.body.backgroundColor', () => {
    const bubble: FlexBubble = {
      type: 'bubble',
      styles: { body: { backgroundColor: '#EEF4FF' } },
      body: { type: 'box', layout: 'vertical', contents: [{ type: 'text', text: 'tinted' }] },
    };
    render(<LineFlexRenderer container={bubble} />);

    const body = screen.getByTestId('flex-bubble-body');
    expect(body.style.background).toBe('rgb(238, 244, 255)');
    expect(body.style.backgroundColor).toBe('rgb(238, 244, 255)');
  });

  it.each([
    ['a number', 123],
    ['a blank string', '   '],
    ['an object', { color: '#EEF4FF' }],
  ])('ignores a bubble background that is %s', (_label, background) => {
    const bubble = {
      type: 'bubble',
      styles: { body: { backgroundColor: background } },
      body: { type: 'box', layout: 'vertical', contents: [{ type: 'text', text: 'plain' }] },
    } as unknown as FlexBubble;
    render(<LineFlexRenderer container={bubble} />);

    expect(screen.getByTestId('flex-bubble-body').style.background).toBe('');
  });
});
