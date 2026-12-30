import { computed, ref, shallowRef } from 'vue'
import { defineStore } from 'pinia'

import type {
  HistoryItemShowOut,
  HistorySearchResultOut,
  ScheduledChatOut,
  SessionOut,
} from '@/api/generated/types.gen'
import {
  getSessionApiV1SessionsSessionIdGet,
  startScheduledChatApiV1HistoryDigestsDigestIdChatPost,
  searchHistoryApiV1HistorySearchGet,
  showHistoryApiV1HistoryHistoricalItemRefGet,
} from '@/api/generated/sdk.gen'
import { setupApiClient } from '@/api/setupClient'
import { useComposerStore } from '@/stores/composer'
import { useSessionsStore } from '@/stores/sessions'
import { useThreadStore } from '@/stores/thread'
import {
  EMPTY_HISTORY_FILTERS,
  toHistoryPanelVm,
  toHistoryQuery,
  toOpenedVm,
  type HistoryFilters,
  type HistoryMatchVm,
  type HistoryPanelVm,
  type HistorySearchQuery,
  type HistoryStatus,
  type OpenedItemVm,
  type OpenedResultInput,
} from '@/vm'
import type { RefVm } from '@/vm/types'

/** Server calls and ambient services the history panel needs, injected for tests. */
export interface HistoryDeps {
  search(query: HistorySearchQuery): Promise<HistorySearchResultOut>
  show(token: string): Promise<HistoryItemShowOut>
  /** "Ask in chat" targets the composer's follow-up chip from a historical entry. */
  askAbout(ref: RefVm): void
  /** Create the scheduled digest's chat, or name the one it already has. */
  startChat(digestId: number): Promise<ScheduledChatOut>
  /** The chat's record, or null when it no longer exists. */
  findChat(sessionId: string): Promise<SessionOut | null>
  /** Switch to the chat; `focusDigest` also points the transcript at its scheduled digest. */
  openChat(session: SessionOut, digestId: number, options?: { focusDigest?: boolean }): void
  /** A chat turned out to be deleted elsewhere. */
  chatDeleted(): void
  chatTitle(sessionId: string): string | null
  /** The visible source catalog, so the dropdown follows discovery. */
  catalog(): { name: string; label: string }[]
  schedule(handler: () => void, ms: number): unknown
  cancel(handle: unknown): void
}

/** How long typing settles before the panel searches. */
export const HISTORY_DEBOUNCE_MS = 250

/** Shown when a failure arrives without a usable message. */
export const SEARCH_FAILED = 'History search failed. Try again.'

/** Shown when opening a historical item fails without a usable message. */
export const OPEN_FAILED = 'Could not open this result.'

/** Shown when the chat cannot be started or looked up and no message came with it. */
export const CHAT_FAILED = 'Could not open the chat. Try again.'

/** Shown when the chat behind Continue chat was deleted elsewhere. */
export const CHAT_DELETED = 'That chat was deleted. Start chat opens a new one from this saved digest.'

/**
 * The server's `detail` for a rejected request. FastAPI puts the safe message
 * there (a 400 uses the message itself), so it can go straight into the panel.
 */
function detailMessage(error: unknown, status: number): string {
  const detail = (error as { detail?: unknown } | undefined)?.detail
  if (typeof detail === 'string' && detail.trim() !== '') {
    return detail
  }
  return `History request failed with status ${status}`
}

/** Production dependencies wired to the generated client and the composer. */
export function defaultHistoryDeps(): HistoryDeps {
  setupApiClient()
  const composer = useComposerStore()
  const sessions = useSessionsStore()
  const thread = useThreadStore()
  return {
    async startChat(digestId): Promise<ScheduledChatOut> {
      const result = await startScheduledChatApiV1HistoryDigestsDigestIdChatPost({
        path: { digest_id: digestId },
      })
      if (result.data === undefined) {
        throw new Error(detailMessage(result.error, result.response?.status ?? 0))
      }
      return result.data
    },
    async findChat(sessionId): Promise<SessionOut | null> {
      const result = await getSessionApiV1SessionsSessionIdGet({
        path: { session_id: sessionId },
      })
      if (result.data !== undefined) {
        return result.data
      }
      if (result.response?.status === 404) {
        return null
      }
      throw new Error(detailMessage(result.error, result.response?.status ?? 0))
    },
    openChat: (session, digestId, options) => {
      // A follow-up target picked in another conversation does not travel with the reader.
      const onScreen = sessions.activeId === session.id
      if (!onScreen) {
        composer.removeRef()
      }
      // Taking focus would pull the caret out of the composer of a freshly started chat.
      if (options?.focusDigest) {
        thread.focusScheduledDigest(session.id, digestId)
      }
      // Opening the open chat loads nothing, so reload it for digests added elsewhere.
      if (onScreen) {
        void thread.reopen(session.id)
      }
      sessions.replaceSession(session)
      sessions.openSession(session.id)
      sessions.flashId = session.id
    },
    chatDeleted: () => {
      void sessions.refreshSessions()
    },
    chatTitle: (sessionId) =>
      sessions.sessions.find((item) => item.id === sessionId)?.title ?? null,
    async search(query): Promise<HistorySearchResultOut> {
      const result = await searchHistoryApiV1HistorySearchGet({ query })
      if (result.data === undefined) {
        throw new Error(detailMessage(result.error, result.response?.status ?? 0))
      }
      return result.data
    },
    async show(token): Promise<HistoryItemShowOut> {
      const result = await showHistoryApiV1HistoryHistoricalItemRefGet({
        path: { historical_item_ref: token },
      })
      if (result.data === undefined) {
        throw new Error(detailMessage(result.error, result.response?.status ?? 0))
      }
      return result.data
    },
    askAbout: (ref) => {
      composer.askAbout(ref)
    },
    catalog: () =>
      composer.sources.map((source) => ({ name: source.name, label: source.label })),
    schedule: (handler, ms) => setTimeout(handler, ms),
    cancel: (handle) => {
      clearTimeout(handle as ReturnType<typeof setTimeout>)
    },
  }
}

/** Reactive history panel state: the filter draft, the results, and the opened item. */
export function createHistoryController(deps: HistoryDeps) {
  const filters = ref<HistoryFilters>({ ...EMPTY_HISTORY_FILTERS })
  const status = ref<HistoryStatus>('idle')
  const result = shallowRef<HistorySearchResultOut | null>(null)
  const error = ref<string | null>(null)
  const openedMatch = shallowRef<HistoryMatchVm | null>(null)
  const openedItem = shallowRef<OpenedItemVm | null>(null)
  const openedStatus = ref<HistoryStatus>('idle')
  const openedError = ref<string | null>(null)
  /** Chats started or found deleted since the search, by digest id. */
  const chatOverrides = ref(new Map<number, string | null>())
  const chatPending = ref<number | null>(null)
  const chatError = ref<{ digestId: number; message: string } | null>(null)
  let pending: unknown = null
  /** Bumped for every request, so a slow answer for an old query is dropped. */
  let seq = 0
  /** The same guard for the show call behind an opened result. */
  let openSeq = 0

  /** Drop the scheduled search, if one is waiting. */
  function cancelPending(): void {
    if (pending !== null) {
      deps.cancel(pending)
      pending = null
    }
  }

  async function run(): Promise<void> {
    pending = null
    const query = toHistoryQuery(filters.value)
    if (query === null) {
      return
    }
    seq += 1
    const current = seq
    status.value = 'loading'
    error.value = null
    try {
      const out = await deps.search(query)
      // A slower request for an older query must not overwrite the newer one.
      if (current !== seq) {
        return
      }
      result.value = out
      status.value = 'ready'
      adoptServerChats(out)
    } catch (caught) {
      if (current !== seq) {
        return
      }
      result.value = null
      status.value = 'error'
      error.value =
        caught instanceof Error && caught.message !== '' ? caught.message : SEARCH_FAILED
    }
  }

  /** A fresh answer from the server replaces what this page remembered. */
  function adoptServerChats(out: HistorySearchResultOut): void {
    const overrides = new Map(chatOverrides.value)
    for (const match of out.matches) {
      overrides.delete(match.ref.digest_id)
      const open = openedMatch.value
      if (open !== null && open.digestId === match.ref.digest_id && open.scheduled === true) {
        openedMatch.value = { ...open, scheduledChatId: match.scheduled_chat_id ?? null }
      }
    }
    chatOverrides.value = overrides
  }

  /** Search the same filters again after a failure. */
  function retry(): void {
    cancelPending()
    void run()
  }

  /** Merge one filter change in, then search once the typing settles. */
  function setFilters(next: Partial<HistoryFilters>): void {
    filters.value = { ...filters.value, ...next }
    if (toHistoryQuery(filters.value) === null) {
      cancelPending()
      // No criterion means no results: drop the old rows and any answer in flight.
      seq += 1
      result.value = null
      error.value = null
      status.value = 'idle'
      return
    }
    cancelPending()
    status.value = 'loading'
    pending = deps.schedule(() => {
      void run()
    }, HISTORY_DEBOUNCE_MS)
  }

  /** Reset every filter, which returns the panel to its idle prompt. */
  function clearFilters(): void {
    closeResult()
    setFilters({ ...EMPTY_HISTORY_FILTERS })
  }

  /** Fetch one historical item for the opened block. */
  async function loadOpened(token: string): Promise<void> {
    openSeq += 1
    const current = openSeq
    openedStatus.value = 'loading'
    openedError.value = null
    try {
      const out = await deps.show(token)
      if (current !== openSeq) {
        return
      }
      openedItem.value = toOpenedVm(out)
      openedStatus.value = 'ready'
    } catch (caught) {
      if (current !== openSeq) {
        return
      }
      openedItem.value = null
      openedStatus.value = 'error'
      openedError.value =
        caught instanceof Error && caught.message !== '' ? caught.message : OPEN_FAILED
    }
  }

  /**
   * Open one result above the list. Reading history never changes the
   * conversation, so this touches nothing but the panel's own state.
   */
  function open(match: HistoryMatchVm): void {
    openedMatch.value = match
    openedItem.value = null
    chatError.value = null
    void loadOpened(match.token)
  }

  /** Close the opened result, dropping any answer still on its way back. */
  function closeResult(): void {
    openSeq += 1
    openedMatch.value = null
    openedItem.value = null
    openedStatus.value = 'idle'
    openedError.value = null
    chatError.value = null
  }

  function rememberChat(digestId: number, chatId: string | null): void {
    chatOverrides.value = new Map(chatOverrides.value).set(digestId, chatId)
  }

  /** Run one chat action at a time, reporting its failure under the button. */
  async function chatAction(digestId: number, action: () => Promise<boolean>): Promise<boolean> {
    if (chatPending.value !== null) {
      return false
    }
    chatPending.value = digestId
    chatError.value = null
    try {
      return await action()
    } catch (caught) {
      chatError.value = {
        digestId,
        message: caught instanceof Error && caught.message !== '' ? caught.message : CHAT_FAILED,
      }
      return false
    } finally {
      chatPending.value = null
    }
  }

  /** Open a chat from a scheduled digest. True once the chat is on screen. */
  function startChat(match: HistoryMatchVm): Promise<boolean> {
    return chatAction(match.digestId, async () => {
      const out = await deps.startChat(match.digestId)
      const session = await deps.findChat(out.session_id)
      if (session === null) {
        throw new Error(CHAT_FAILED)
      }
      rememberChat(match.digestId, session.id)
      deps.openChat(session, match.digestId)
      return true
    })
  }

  /** Return to the digest's chat, or fall back to Start chat when it is gone. */
  function continueChat(match: HistoryMatchVm): Promise<boolean> {
    return chatAction(match.digestId, async () => {
      const remembered = chatOverrides.value.get(match.digestId)
      const chatId = remembered === undefined ? match.scheduledChatId : remembered
      if (chatId === null || chatId === undefined) {
        return false
      }
      const session = await deps.findChat(chatId)
      if (session === null) {
        rememberChat(match.digestId, null)
        chatError.value = { digestId: match.digestId, message: CHAT_DELETED }
        deps.chatDeleted()
        return false
      }
      deps.openChat(session, match.digestId, { focusDigest: true })
      return true
    })
  }

  /** "Ask in chat" on the opened entry: set the composer's follow-up target. */
  function askInChat(ref: RefVm): void {
    deps.askAbout(ref)
  }

  const openedInput = computed<OpenedResultInput | null>(() => {
    const match = openedMatch.value
    return match === null
      ? null
      : {
          match,
          status: openedStatus.value,
          item: openedItem.value,
          error: openedError.value,
          chat: chatState(match),
        }
  })

  function chatState(match: HistoryMatchVm) {
    const remembered = chatOverrides.value.get(match.digestId)
    const chatId = remembered === undefined ? match.scheduledChatId : remembered
    return {
      title: chatId === null || chatId === undefined ? null : deps.chatTitle(chatId),
      pending: chatPending.value === match.digestId,
      error: chatError.value?.digestId === match.digestId ? chatError.value.message : null,
    }
  }

  const vm = computed<HistoryPanelVm>(() =>
    toHistoryPanelVm({
      filters: filters.value,
      status: status.value,
      result: result.value,
      error: error.value,
      opened: openedInput.value,
      catalog: deps.catalog(),
      chatOverrides: chatOverrides.value,
    }),
  )

  return {
    vm,
    setFilters,
    clearFilters,
    retry,
    open,
    closeResult,
    askInChat,
    startChat,
    continueChat,
  }
}

export type HistoryController = ReturnType<typeof createHistoryController>

export const useHistoryStore = defineStore('history', () =>
  createHistoryController(defaultHistoryDeps()),
)
