import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { RefObject } from 'react';

import type { ConnectionState, ConversationUpdatePayload, Message } from '@/lib/websocket/types';
import type { Conversation } from '../../_types';
import { useLiveChatStore } from '../../_store/liveChatStore';
import { useMessageFlow } from '../useMessageFlow';
import { useConversationSync } from '../useConversationSync';

vi.mock('next/navigation', () => ({
  useSearchParams: () => ({ get: () => null }),
}));

const ref = <T,>(value: T): RefObject<T> => ({ current: value });

const makeMsg = (over: Partial<Message>): Message => ({
  id: 1,
  line_user_id: 'U1',
  direction: 'INCOMING',
  content: 'msg',
  message_type: 'text',
  sender_role: 'USER',
  created_at: '2026-11-29T10:00:00.000Z',
  ...over,
});

const makeConv = (id: string, over: Partial<Conversation> = {}): Conversation => ({
  line_user_id: id,
  display_name: `User ${id}`,
  picture_url: '',
  friend_status: 'ACTIVE',
  chat_mode: 'HUMAN',
  unread_count: 0,
  ...over,
});

describe('Unit 2 Live-Chat Dedup, Ordering and Stale Sidebar Protection (#04, #17)', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }));
    useLiveChatStore.getState().resetTransient();
    useLiveChatStore.setState({
      selectedId: 'U1',
      conversations: [
        makeConv('U1', {
          unread_count: 1,
          last_message: {
            id: 20,
            content: 'newer message',
            created_at: '2026-11-29T10:05:00.000Z',
          },
          last_user_activity_at: '2026-11-29T10:05:00.000Z',
        }),
        makeConv('U2', {
          unread_count: 4,
          last_message: {
            id: 30,
            content: 'u2 latest',
            created_at: '2026-11-29T10:06:00.000Z',
          },
          last_user_activity_at: '2026-11-29T10:06:00.000Z',
        }),
      ],
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('deduplicates same-tick dual deliveries and rings notification once', () => {
    const playNotification = vi.fn();
    const { result } = renderHook(() =>
      useMessageFlow({
        selectedIdRef: ref('U1'),
        wsStatusRef: ref<ConnectionState>('connected'),
        wsSendMessageRef: ref(() => true),
        playNotification,
        fetchChatDetail: vi.fn().mockResolvedValue(undefined),
        fetchConversations: vi.fn().mockResolvedValue(undefined),
      }),
    );

    const dupMsg = makeMsg({
      id: 21,
      content: 'hello twice',
      created_at: '2026-11-29T10:06:00.000Z',
    });

    act(() => {
      // Simulate two synchronous WS frames in one React render tick before useEffect runs.
      result.current.handleNewMessage(dupMsg);
      result.current.handleNewMessage(dupMsg);
    });

    expect(useLiveChatStore.getState().messages.map((m) => m.id)).toEqual([21]);
    expect(playNotification).toHaveBeenCalledTimes(1);
  });

  it('inserts delayed out-of-order recovery messages chronologically without regressing sidebar or read ack', () => {
    const playNotification = vi.fn();
    const markConversationRead = vi.fn().mockResolvedValue(true);
    const visibilitySpy = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    const focusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);

    const { result } = renderHook(() =>
      useMessageFlow({
        selectedIdRef: ref('U1'),
        wsStatusRef: ref<ConnectionState>('connected'),
        wsSendMessageRef: ref(() => true),
        playNotification,
        fetchChatDetail: vi.fn().mockResolvedValue(undefined),
        fetchConversations: vi.fn().mockResolvedValue(undefined),
        markConversationRead,
      }),
    );

    act(() => {
      result.current.handleNewMessage(
        makeMsg({ id: 20, content: 'newer message', created_at: '2026-11-29T10:05:00.000Z' }),
      );
      // Delayed recovery for an older message (id=19) arrives later:
      result.current.handleNewMessage(
        makeMsg({ id: 19, content: 'older delayed message', created_at: '2026-11-29T10:04:00.000Z' }),
      );
    });

    expect(useLiveChatStore.getState().messages.map((m) => m.id)).toEqual([19, 20]);
    const convU1 = useLiveChatStore.getState().conversations.find((c) => c.line_user_id === 'U1');
    expect(convU1?.last_message?.content).toBe('newer message');
    expect(markConversationRead).toHaveBeenCalledTimes(1);
    expect(markConversationRead).toHaveBeenCalledWith('U1', '2026-11-29T10:05:00.000Z');

    visibilitySpy.mockRestore();
    focusSpy.mockRestore();
  });

  it('deduplicates delayed WS delivery of an HTTP-loaded message', () => {
    const playNotification = vi.fn();
    useLiveChatStore.getState().setMessages([
      makeMsg({ id: 55, content: 'already loaded over HTTP', created_at: '2026-11-29T10:07:00.000Z' }),
    ]);

    const { result } = renderHook(() =>
      useMessageFlow({
        selectedIdRef: ref('U1'),
        wsStatusRef: ref<ConnectionState>('connected'),
        wsSendMessageRef: ref(() => true),
        playNotification,
        fetchChatDetail: vi.fn().mockResolvedValue(undefined),
        fetchConversations: vi.fn().mockResolvedValue(undefined),
      }),
    );

    act(() => {
      result.current.handleNewMessage(
        makeMsg({ id: 55, content: 'already loaded over HTTP', created_at: '2026-11-29T10:07:00.000Z' }),
      );
    });

    expect(useLiveChatStore.getState().messages).toHaveLength(1);
    expect(playNotification).not.toHaveBeenCalled();

    act(() => {
      useLiveChatStore.getState().resetTransient();
    });
    expect(useLiveChatStore.getState().httpKnownMessageIds.size).toBe(0);
  });

  it('preserves unread_count when registration-race update omits it and rejects stale sidebar jump', () => {
    const { result, unmount } = renderHook(() =>
      useConversationSync({
        selectedIdRef: ref('U1'),
        wsStatusRef: ref<ConnectionState>('connected'),
      }),
    );

    const staleUpdate: ConversationUpdatePayload = {
      line_user_id: 'U1',
      display_name: 'User U1',
      chat_mode: 'HUMAN',
      last_message: {
        id: 18,
        content: 'stale preview',
        created_at: '2026-11-29T10:01:00.000Z',
      },
      last_user_activity_at: '2026-11-29T10:01:00.000Z',
    };

    const raceSyncU2: ConversationUpdatePayload = {
      line_user_id: 'U2',
      display_name: 'User U2',
      chat_mode: 'HUMAN',
    };

    act(() => {
      result.current.handleConversationUpdate(staleUpdate);
      result.current.handleConversationUpdate(raceSyncU2);
    });

    const convs = useLiveChatStore.getState().conversations;
    // U2 stays above U1 because U1 update was stale (older than U1 id=20 & U2 10:06)
    expect(convs.find((c) => c.line_user_id === 'U1')?.last_message?.content).toBe('newer message');
    expect(convs.find((c) => c.line_user_id === 'U2')?.unread_count).toBe(4);
    unmount();
  });
});
