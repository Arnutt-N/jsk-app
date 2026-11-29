import { create } from 'zustand'
import { devtools } from 'zustand/middleware'
import type { Message, ConnectionState } from '@/lib/websocket/types'
import type { ClaimContender, Conversation, CurrentChat, OnlineOperator } from '../_types'
import { compareMessagesChronological } from '../_hooks/liveChatApi'

// ──────────────────────────────────────────────
// UI state for new features (not in current reducer)
// ──────────────────────────────────────────────
export interface ToastNotification {
  id: string
  title: string
  message: string
  avatar?: string
  type: 'message' | 'system'
  // L9.4: Visual variant for system toasts. 'success' shows a green icon
  // (e.g. WebSocket restored), 'warning' shows amber (default for system).
  variant?: 'success' | 'warning'
  timestamp: number
  // Present only for clickable 'message' toasts — opens that conversation on click.
  lineUserId?: string
}

// ──────────────────────────────────────────────
// Full store: mirrors ChatState + UI extensions
// ──────────────────────────────────────────────
interface LiveChatState {
  // Core data (mirrors useChatReducer exactly)
  conversations: Conversation[]
  selectedId: string | null
  currentChat: CurrentChat | null
  messages: Message[]
  loading: boolean
  backendOnline: boolean
  filterStatus: string | null
  searchQuery: string
  inputText: string
  sending: boolean
  claiming: boolean
  showCustomerPanel: boolean
  activeActionMenu: string | null
  showTransferDialog: boolean
  showCannedPicker: boolean
  soundEnabled: boolean
  pendingMessages: Set<string>
  failedMessages: Map<string, string>
  // temp_ids whose failure must NOT be retried (e.g. the backend confirmed the
  // message already reached LINE — a resend would duplicate it for the customer)
  nonRetryableMessages: Set<string>
  httpKnownMessageIds: Set<number>
  hasMoreHistory: boolean
  isLoadingHistory: boolean
  // L9.4 (unread divider): Captures the unread count at the moment a
  // conversation is opened, BEFORE it's cleared to 0. Used by ChatArea to
  // render the UnreadDivider at the correct position. Reset on switch.
  initialUnreadCount: number
  // Stable message ID for the unread divider — survives history prepend
  // (index-based position drifts when older messages are loaded).
  firstUnreadMessageId: number | null

  // WS session state (single source of truth — was Context-local useState)
  wsStatus: ConnectionState
  onlineOperators: OnlineOperator[]
  claimContenders: Record<string, ClaimContender>
  typingUsersCount: number

  // UI extensions (new features)
  showEmojiPicker: boolean
  showStickerPicker: boolean
  showQuickReplies: boolean
  inputExpanded: boolean
  notifications: ToastNotification[]
  liveMessage: string
}

interface LiveChatActions {
  // Data actions
  setConversations: (conversations: Conversation[]) => void
  selectChat: (id: string | null) => void
  setCurrentChat: (chat: CurrentChat | null) => void
  setMessages: (messages: Message[]) => void
  addMessage: (message: Message) => void
  upsertOrderedRoomMessage: (message: Message) => { inserted: boolean; upgradedOptimistic: boolean }
  recordHttpKnownMessages: (messages: Message[]) => void
  prependMessages: (messages: Message[]) => void
  setLoading: (loading: boolean) => void
  setBackendOnline: (online: boolean) => void
  setFilterStatus: (status: string | null) => void
  setSearchQuery: (query: string) => void
  setInputText: (text: string) => void
  setSending: (sending: boolean) => void
  setClaiming: (claiming: boolean) => void
  setShowCustomerPanel: (show: boolean) => void
  toggleCustomerPanel: () => void
  setActiveActionMenu: (id: string | null) => void
  setShowTransferDialog: (show: boolean) => void
  setShowCannedPicker: (show: boolean) => void
  setSoundEnabled: (enabled: boolean) => void
  addPending: (tempId: string) => void
  removePending: (tempId: string) => void
  setFailed: (tempId: string, error: string, retryable?: boolean) => void
  clearFailed: (tempId: string) => void
  setHasMoreHistory: (hasMore: boolean) => void
  setIsLoadingHistory: (loading: boolean) => void
  setInitialUnreadCount: (count: number) => void
  setFirstUnreadMessageId: (id: number | null) => void
  markRead: (lineUserId: string) => void
  updateConversationFlags: (
    lineUserId: string,
    patch: Partial<Pick<Conversation, 'is_pinned' | 'is_muted' | 'is_spam'>>,
  ) => void
  removeConversation: (lineUserId: string) => void

  // WS session actions
  setWsStatus: (status: ConnectionState) => void
  setOnlineOperators: (operators: OnlineOperator[]) => void
  setClaimContenders: (
    updater:
      | Record<string, ClaimContender>
      | ((prev: Record<string, ClaimContender>) => Record<string, ClaimContender>),
  ) => void
  setTypingUsersCount: (count: number) => void

  // UI extension actions
  toggleEmojiPicker: () => void
  toggleStickerPicker: () => void
  toggleQuickReplies: () => void
  toggleInputExpanded: () => void
  closeAllPickers: () => void
  addNotification: (notification: Omit<ToastNotification, 'id' | 'timestamp'>) => void
  removeNotification: (id: string) => void
  resetTransient: () => void
}

type LiveChatStore = LiveChatState & LiveChatActions

const initialState: LiveChatState = {
  conversations: [],
  selectedId: null,
  currentChat: null,
  messages: [],
  loading: true,
  backendOnline: true,
  filterStatus: null,
  searchQuery: '',
  inputText: '',
  sending: false,
  claiming: false,
  showCustomerPanel: true,
  activeActionMenu: null,
  showTransferDialog: false,
  showCannedPicker: false,
  soundEnabled: true,
  pendingMessages: new Set(),
  failedMessages: new Map(),
  nonRetryableMessages: new Set(),
  httpKnownMessageIds: new Set(),
  hasMoreHistory: true,
  isLoadingHistory: false,
  initialUnreadCount: 0,
  firstUnreadMessageId: null,
  wsStatus: 'disconnected',
  onlineOperators: [],
  claimContenders: {},
  typingUsersCount: 0,
  showEmojiPicker: false,
  showStickerPicker: false,
  showQuickReplies: false,
  inputExpanded: false,
  notifications: [],
  liveMessage: '',
}

export const useLiveChatStore = create<LiveChatStore>()(
  devtools(
    (set) => ({
      ...initialState,

      // Data actions (1:1 with reducer cases)
      setConversations: (conversations) => set({ conversations }),
      selectChat: (id) => set({ selectedId: id }),
      setCurrentChat: (chat) => set({ currentChat: chat }),
      setMessages: (messages) => set((s) => {
        const nextKnown = new Set(s.httpKnownMessageIds)
        for (const msg of messages) {
          if (msg.id > 0) nextKnown.add(msg.id)
        }
        return {
          messages: [...messages].sort(compareMessagesChronological),
          httpKnownMessageIds: nextKnown,
        }
      }),
      recordHttpKnownMessages: (messages) => set((s) => {
        const nextKnown = new Set(s.httpKnownMessageIds)
        for (const msg of messages) {
          if (msg.id > 0) nextKnown.add(msg.id)
        }
        return { httpKnownMessageIds: nextKnown }
      }),
      upsertOrderedRoomMessage: (message) => {
        let outcome = { inserted: false, upgradedOptimistic: false }
        set((s) => {
          const existingIdx = s.messages.findIndex(
            (m) => (message.id > 0 && m.id === message.id)
              || (Boolean(message.temp_id) && m.temp_id === message.temp_id),
          )
          const nextKnown = new Set(s.httpKnownMessageIds)
          if (message.id > 0) nextKnown.add(message.id)

          if (existingIdx >= 0) {
            const current = s.messages[existingIdx]
            const upgradedOptimistic = Boolean(
              message.temp_id
              && current.temp_id === message.temp_id
              && current.id === 0
              && message.id > 0,
            )
            const merged: Message = { ...current, ...message }
            const nextMessages = [...s.messages]
            nextMessages[existingIdx] = merged
            nextMessages.sort(compareMessagesChronological)
            outcome = { inserted: false, upgradedOptimistic }
            return { messages: nextMessages, httpKnownMessageIds: nextKnown }
          }

          const nextMessages = [...s.messages, message].sort(compareMessagesChronological)
          outcome = { inserted: true, upgradedOptimistic: false }
          return {
            messages: nextMessages,
            httpKnownMessageIds: nextKnown,
            liveMessage: message.direction === 'INCOMING'
              ? `ข้อความใหม่จาก ${message.operator_name || s.currentChat?.display_name || 'ผู้ใช้'}`
              : s.liveMessage,
          }
        })
        return outcome
      },
      addMessage: (message) => set((s) => {
        const nextKnown = new Set(s.httpKnownMessageIds)
        if (message.id > 0) nextKnown.add(message.id)
        return {
          messages: [...s.messages, message],
          httpKnownMessageIds: nextKnown,
          liveMessage: message.direction === 'INCOMING'
            ? `ข้อความใหม่จาก ${message.operator_name || s.currentChat?.display_name || 'ผู้ใช้'}`
            : s.liveMessage,
        }
      }),
      prependMessages: (messages) => set((s) => {
        const nextKnown = new Set(s.httpKnownMessageIds)
        const existingIds = new Set(s.messages.filter((m) => m.id > 0).map((m) => m.id))
        const uniqueOlder: Message[] = []
        for (const msg of messages) {
          if (msg.id > 0) {
            nextKnown.add(msg.id)
            if (existingIds.has(msg.id)) continue
          }
          uniqueOlder.push(msg)
        }
        return {
          messages: [...uniqueOlder, ...s.messages].sort(compareMessagesChronological),
          httpKnownMessageIds: nextKnown,
        }
      }),
      setLoading: (loading) => set({ loading }),
      setBackendOnline: (online) => set({ backendOnline: online }),
      setFilterStatus: (status) => set({ filterStatus: status }),
      setSearchQuery: (query) => set({ searchQuery: query }),
      setInputText: (text) => set((s) => ({
        inputText: text,
        showCannedPicker: text === '/' ? true : text.startsWith('/') ? s.showCannedPicker : false,
      })),
      setSending: (sending) => set({ sending }),
      setClaiming: (claiming) => set({ claiming }),
      setShowCustomerPanel: (show) => set({ showCustomerPanel: show }),
      toggleCustomerPanel: () => set((s) => ({ showCustomerPanel: !s.showCustomerPanel })),
      setActiveActionMenu: (id) => set({ activeActionMenu: id }),
      setShowTransferDialog: (show) => set({ showTransferDialog: show }),
      setShowCannedPicker: (show) => set({ showCannedPicker: show }),
      setSoundEnabled: (enabled) => set({ soundEnabled: enabled }),
      addPending: (tempId) => set((s) => {
        const next = new Set(s.pendingMessages)
        next.add(tempId)
        return { pendingMessages: next }
      }),
      removePending: (tempId) => set((s) => {
        const next = new Set(s.pendingMessages)
        next.delete(tempId)
        return { pendingMessages: next }
      }),
      setFailed: (tempId, error, retryable = true) => set((s) => {
        const next = new Map(s.failedMessages)
        next.set(tempId, error)
        const nextNonRetryable = new Set(s.nonRetryableMessages)
        if (retryable) {
          nextNonRetryable.delete(tempId)
        } else {
          nextNonRetryable.add(tempId)
        }
        return { failedMessages: next, nonRetryableMessages: nextNonRetryable }
      }),
      clearFailed: (tempId) => set((s) => {
        const next = new Map(s.failedMessages)
        next.delete(tempId)
        const nextNonRetryable = new Set(s.nonRetryableMessages)
        nextNonRetryable.delete(tempId)
        return { failedMessages: next, nonRetryableMessages: nextNonRetryable }
      }),
      setHasMoreHistory: (hasMore) => set({ hasMoreHistory: hasMore }),
      setIsLoadingHistory: (loading) => set({ isLoadingHistory: loading }),
      setInitialUnreadCount: (count) => set({ initialUnreadCount: count }),
      setFirstUnreadMessageId: (id) => set({ firstUnreadMessageId: id }),
      markRead: (lineUserId) => set((s) => ({
        conversations: s.conversations.map((c) =>
          c.line_user_id === lineUserId ? { ...c, unread_count: 0 } : c),
      })),
      updateConversationFlags: (lineUserId, patch) => set((s) => ({
        conversations: s.conversations.map((c) =>
          c.line_user_id === lineUserId ? { ...c, ...patch } : c),
      })),
      removeConversation: (lineUserId) => set((s) => ({
        conversations: s.conversations.filter((c) => c.line_user_id !== lineUserId),
      })),

      // WS session actions
      setWsStatus: (status) => set({ wsStatus: status }),
      setOnlineOperators: (operators) => set({ onlineOperators: operators }),
      setClaimContenders: (updater) => set((s) => ({
        claimContenders: typeof updater === 'function' ? updater(s.claimContenders) : updater,
      })),
      setTypingUsersCount: (count) => set({ typingUsersCount: count }),

      // UI extension actions
      toggleEmojiPicker: () => set((s) => ({
        showEmojiPicker: !s.showEmojiPicker,
        showStickerPicker: false,
        showQuickReplies: false,
      })),
      toggleStickerPicker: () => set((s) => ({
        showStickerPicker: !s.showStickerPicker,
        showEmojiPicker: false,
        showQuickReplies: false,
      })),
      toggleQuickReplies: () => set((s) => ({
        showQuickReplies: !s.showQuickReplies,
        showEmojiPicker: false,
        showStickerPicker: false,
      })),
      toggleInputExpanded: () => set((s) => ({ inputExpanded: !s.inputExpanded })),
      closeAllPickers: () => set({
        showEmojiPicker: false,
        showStickerPicker: false,
        showQuickReplies: false,
      }),
      addNotification: (notification) => set((s) => {
        const next = [...s.notifications, {
          ...notification,
          id: `toast-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          timestamp: Date.now(),
        }]
        return { notifications: next.length > 5 ? next.slice(next.length - 5) : next }
      }),
      removeNotification: (id) => set((s) => ({
        notifications: s.notifications.filter((n) => n.id !== id),
      })),
      resetTransient: () => set({
        selectedId: null,
        currentChat: null,
        messages: [],
        inputText: '',
        sending: false,
        claiming: false,
        activeActionMenu: null,
        showTransferDialog: false,
        showCannedPicker: false,
        pendingMessages: new Set(),
        failedMessages: new Map(),
        nonRetryableMessages: new Set(),
        httpKnownMessageIds: new Set(),
        hasMoreHistory: true,
        isLoadingHistory: false,
        initialUnreadCount: 0,
        firstUnreadMessageId: null,
        typingUsersCount: 0,
        claimContenders: {},
        showEmojiPicker: false,
        showStickerPicker: false,
        showQuickReplies: false,
        inputExpanded: false,
        notifications: [],
        liveMessage: '',
      }),
    }),
    { name: 'LiveChatStore' }
  )
)
