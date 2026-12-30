import { createPinia, setActivePinia } from 'pinia'
import { describe, expect, it, vi } from 'vitest'

import type {
  HistoryItemShowOut,
  HistorySearchMatchOut,
  HistorySearchResultOut,
  SessionOut,
} from '@/api/generated/types.gen'
import {
  createHistoryController,
  defaultHistoryDeps,
  type HistoryDeps,
} from '@/stores/history'
import { useSessionsStore } from '@/stores/sessions'
import { useThreadStore } from '@/stores/thread'
import type { HistorySearchQuery } from '@/vm'
import type { RefVm } from '@/vm/types'

const MATCH: HistorySearchMatchOut = {
  ref: { token: 'd15r9', digest_id: 15, run_id: 4, entry_id: 9, rank: 9 },
  generated_at: '2026-10-01T20:04:00',
  source_kind: 'juya',
  title: 'Moonshot ships Kimi K3',
  url: 'https://example.com/kimi-k3',
  excerpt: 'A longer context window.',
  score: 4,
  topics: ['Model releases'],
}

function resultOut(overrides: Partial<HistorySearchResultOut> = {}): HistorySearchResultOut {
  return {
    matches: [MATCH],
    scanned_count: 42,
    archive_truncated: false,
    caveats: [],
    ...overrides,
  }
}

function showOut(overrides: Partial<HistoryItemShowOut> = {}): HistoryItemShowOut {
  return {
    token: 'd15r9',
    markdown: '# Moonshot ships Kimi K3',
    entry: {
      source_kind: 'zhihu',
      source_id: 'zhihu-9',
      title: 'Why small models are winning',
      source_name: 'Zhihu',
      source_url: 'https://www.zhihu.com/question/123',
      summary: 'A discussion of small model deployments.',
      why_it_matters: 'Cheaper inference changes what is worth building.',
      background_knowledge: 'Small models trade accuracy for cost.',
      follow_up_action: 'read',
      confidence_caveat: 'Single thread.',
      display_rank: 9,
    },
    ...overrides,
  }
}

interface Timer {
  handler: () => void
  ms: number
  cancelled: boolean
}

interface Harness {
  deps: HistoryDeps
  searches: HistorySearchQuery[]
  shows: string[]
  askedRefs: RefVm[]
  timers: Timer[]
  chats: { started: number[]; opened: [string, number][]; deletedCount: number }
  /** Run the scheduled work that is still pending, then settle its promises. */
  flush(): Promise<void>
  /** Let an already started request finish. */
  settle(): Promise<void>
}

interface HarnessOptions {
  search?(query: HistorySearchQuery): Promise<HistorySearchResultOut>
  show?(token: string): Promise<HistoryItemShowOut>
  startChat?(digestId: number): Promise<{ session_id: string; created: boolean }>
  findChat?(sessionId: string): Promise<SessionOut | null>
}

function chatSession(id: string): SessionOut {
  return {
    id,
    title: 'Scheduled digest for 2026-09-16',
    connector_names: null,
    items_per_source: null,
    created_at: '2026-09-16T08:00:00Z',
    updated_at: '2026-09-16T08:00:00Z',
    digest_count: 1,
    active_request_id: null,
  }
}

function makeHistory(options: HarnessOptions = {}): Harness {
  const searches: HistorySearchQuery[] = []
  const shows: string[] = []
  const askedRefs: RefVm[] = []
  const timers: Timer[] = []
  const chats: Harness['chats'] = { started: [], opened: [], deletedCount: 0 }

  const deps: HistoryDeps = {
    async search(query): Promise<HistorySearchResultOut> {
      searches.push(query)
      return options.search === undefined ? resultOut() : options.search(query)
    },
    async show(token): Promise<HistoryItemShowOut> {
      shows.push(token)
      return options.show === undefined ? showOut({ token }) : options.show(token)
    },
    askAbout: (ref) => {
      askedRefs.push(ref)
    },
    startChat: async (digestId) => {
      chats.started.push(digestId)
      return options.startChat === undefined
        ? { session_id: 'chat-new', created: true }
        : options.startChat(digestId)
    },
    findChat: async (sessionId) =>
      options.findChat === undefined ? chatSession(sessionId) : options.findChat(sessionId),
    openChat: (session, digestId) => {
      chats.opened.push([session.id, digestId])
    },
    chatDeleted: () => {
      chats.deletedCount += 1
    },
    chatTitle: (sessionId) => (sessionId === 'chat-1' ? 'Scheduled digest for 2026-09-16' : null),
    catalog: () => [
      { name: 'juya', label: 'Juya' },
      { name: 'github', label: 'GitHub' },
    ],
    schedule: (handler, ms) => {
      const timer: Timer = { handler, ms, cancelled: false }
      timers.push(timer)
      return timer
    },
    cancel: (handle) => {
      const timer = handle as Timer
      timer.cancelled = true
    },
  }

  async function settle(): Promise<void> {
    await new Promise((resolve) => setTimeout(resolve, 0))
  }

  async function flush(): Promise<void> {
    for (const timer of timers.splice(0)) {
      if (!timer.cancelled) {
        timer.handler()
      }
    }
    await settle()
  }

  return { deps, searches, shows, askedRefs, timers, chats, flush, settle }
}

describe('history search', () => {
  it('collapses keystrokes into one debounced request with the mapped query', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'gguf' })
    controller.setFilters({ text: 'gguf quant' })

    expect(harness.searches).toEqual([])
    expect(harness.timers).toHaveLength(2)
    expect(harness.timers[0]?.cancelled).toBe(true)
    expect(harness.timers[1]?.ms).toBe(250)

    await harness.flush()

    expect(harness.searches).toEqual([{ text: 'gguf quant', limit: 10 }])
  })

  it('fills the results and the count line from the response', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'qwen', source: 'hf' })
    expect(controller.vm.value.state).toBe('loading')

    await harness.flush()

    expect(harness.searches).toEqual([{ text: 'qwen', sources: 'huggingface', limit: 10 }])
    expect(controller.vm.value.state).toBe('results')
    expect(controller.vm.value.countLabel).toBe('1 result · 2 filters')
    expect(controller.vm.value.matches.map((match) => match.token)).toEqual(['d15r9'])
    expect(controller.vm.value.matches[0]?.label).toBe('Juya')
  })

  it('drops a response that arrives after the filters moved on', async () => {
    const pending: ((out: HistorySearchResultOut) => void)[] = []
    const harness = makeHistory({
      search: () =>
        new Promise<HistorySearchResultOut>((resolve) => {
          pending.push(resolve)
        }),
    })
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'first' })
    await harness.flush()
    controller.setFilters({ text: 'second' })
    await harness.flush()

    expect(harness.searches).toEqual([
      { text: 'first', limit: 10 },
      { text: 'second', limit: 10 },
    ])

    pending[1]?.(resultOut({ matches: [MATCH, MATCH] }))
    await harness.settle()
    expect(controller.vm.value.matches).toHaveLength(2)

    pending[0]?.(resultOut({ matches: [] }))
    await harness.settle()

    expect(controller.vm.value.state).toBe('results')
    expect(controller.vm.value.matches).toHaveLength(2)
  })

  it('returns to idle and drops the results when the last filter is cleared', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'gguf' })
    await harness.flush()
    expect(controller.vm.value.state).toBe('results')

    controller.setFilters({ text: '   ' })
    await harness.flush()

    expect(harness.searches).toHaveLength(1)
    expect(controller.vm.value.state).toBe('idle')
    expect(controller.vm.value.matches).toEqual([])
    expect(controller.vm.value.countLabel).toBe('')
    expect(controller.vm.value.notes).toEqual([])
  })
})

describe('history states', () => {
  it('reports no matches with the copy, the filters behind it, and a clear action', async () => {
    const harness = makeHistory({ search: async () => resultOut({ matches: [] }) })
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'zzz' })
    await harness.flush()

    expect(controller.vm.value.state).toBe('empty')
    expect(controller.vm.value.emptyTitle).toBe('No matches')
    expect(controller.vm.value.emptyBody).toBe(
      'Nothing in past digests matches “zzz”. Try a broader term or remove a filter.',
    )
    expect(controller.vm.value.countLabel).toBe('0 results · 1 filter')
  })

  it('names the source, the topic, and the dates in the no-match copy', async () => {
    const harness = makeHistory({ search: async () => resultOut({ matches: [] }) })
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ source: 'juya', topic: 'Headlines' })
    await harness.flush()
    expect(controller.vm.value.emptyBody).toBe(
      'Nothing in past digests matches from Juya in Headlines. Try a broader term or remove a filter.',
    )

    controller.setFilters({ source: 'all', topic: '', from: '2026-09-01' })
    await harness.flush()
    expect(controller.vm.value.emptyBody).toBe(
      'Nothing in past digests matches in the selected date range. Try a broader term or remove a filter.',
    )
  })

  it('clears every filter back to the idle prompt', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'qwen', source: 'hf' })
    await harness.flush()
    expect(controller.vm.value.state).toBe('results')

    controller.clearFilters()

    expect(controller.vm.value.filters).toEqual({
      text: '',
      source: 'all',
      topic: '',
      from: '',
      to: '',
    })
    expect(controller.vm.value.state).toBe('idle')
    expect(controller.vm.value.emptyTitle).toBe('Search past digests')
  })

  it('shows the failure inline and recovers when the search is retried', async () => {
    let failing = true
    const harness = makeHistory({
      search: async () => {
        if (failing) {
          throw new Error("Unknown source 'typo'; allowed: github, juya, zhihu")
        }
        return resultOut()
      },
    })
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'qwen' })
    await harness.flush()

    expect(controller.vm.value.state).toBe('error')
    expect(controller.vm.value.error).toBe(
      "Unknown source 'typo'; allowed: github, juya, zhihu",
    )
    expect(controller.vm.value.matches).toEqual([])

    failing = false
    controller.retry()
    await harness.settle()

    expect(harness.searches).toHaveLength(2)
    expect(controller.vm.value.state).toBe('results')
    expect(controller.vm.value.error).toBeNull()
    expect(controller.vm.value.matches).toHaveLength(1)
  })

  it('uses its own copy when the failure is not an Error', async () => {
    const harness = makeHistory({
      search: async () => {
        throw 'offline'
      },
    })
    const controller = createHistoryController(harness.deps)

    controller.setFilters({ text: 'qwen' })
    await harness.flush()

    expect(controller.vm.value.state).toBe('error')
    expect(controller.vm.value.error).toBe('History search failed. Try again.')
  })
})

describe('history opened result', () => {
  async function opened() {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()
    return { harness, controller, match: controller.vm.value.matches[0]! }
  }

  it('fetches the historical item and renders its entry without touching the filters', async () => {
    const { harness, controller, match } = await opened()

    expect(controller.vm.value.opened).toBeNull()

    controller.open(match)
    expect(controller.vm.value.opened?.loading).toBe(true)
    expect(controller.vm.value.opened?.match.token).toBe('d15r9')

    await harness.settle()

    expect(harness.shows).toEqual(['d15r9'])
    expect(controller.vm.value.opened?.loading).toBe(false)
    expect(controller.vm.value.opened?.error).toBeNull()
    expect(controller.vm.value.opened?.item?.entry).toMatchObject({
      kind: 'zhihu',
      rank: 9,
      title: 'Why small models are winning',
    })
    // Opening is read-only: the results and the filters stay as they were.
    expect(controller.vm.value.state).toBe('results')
    expect(controller.vm.value.matches).toHaveLength(1)
    expect(harness.searches).toHaveLength(1)
  })

  it('reports a failed open inline and keeps the results', async () => {
    const harness = makeHistory({
      show: async () => {
        throw new Error('historical item not found')
      },
    })
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()

    controller.open(controller.vm.value.matches[0]!)
    await harness.settle()

    expect(controller.vm.value.opened?.loading).toBe(false)
    expect(controller.vm.value.opened?.error).toBe('historical item not found')
    expect(controller.vm.value.opened?.item).toBeNull()
    expect(controller.vm.value.state).toBe('results')
  })

  it('uses its own copy when the open failure is not an Error', async () => {
    const harness = makeHistory({
      show: async () => {
        throw { status: 404 }
      },
    })
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()

    controller.open(controller.vm.value.matches[0]!)
    await harness.settle()

    expect(controller.vm.value.opened?.error).toBe('Could not open this result.')
  })

  it('closes the opened result and leaves the list alone', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()
    controller.open(controller.vm.value.matches[0]!)
    await harness.settle()

    controller.closeResult()

    expect(controller.vm.value.opened).toBeNull()
    expect(controller.vm.value.state).toBe('results')
    expect(controller.vm.value.matches).toHaveLength(1)
  })

  it('asks in chat about the entry the user opened', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()
    controller.open(controller.vm.value.matches[0]!)
    await harness.settle()

    const expected: RefVm = {
      digestId: MATCH.ref.digest_id,
      rank: MATCH.ref.rank,
      title: 'Why small models are winning',
    }
    controller.askInChat(expected)

    expect(harness.askedRefs).toEqual([expected])
  })

  it('closes the opened result when the filters are cleared', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'qwen' })
    await harness.flush()
    controller.open(controller.vm.value.matches[0]!)
    await harness.settle()
    expect(controller.vm.value.opened).not.toBeNull()

    controller.clearFilters()

    expect(controller.vm.value.opened).toBeNull()
    expect(controller.vm.value.state).toBe('idle')
    expect(controller.vm.value.matches).toEqual([])
  })
})

describe('history idle state', () => {
  it('makes no request and shows the idle prompt until a filter is set', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    expect(controller.vm.value.state).toBe('idle')
    expect(controller.vm.value.emptyTitle).toBe('Search past digests')
    expect(controller.vm.value.emptyBody).toBe(
      'Enter text, a source, a topic or a date range.',
    )

    await harness.flush()

    expect(harness.searches).toEqual([])
    expect(controller.vm.value.countLabel).toBe('')
    expect(controller.vm.value.matches).toEqual([])
    expect(controller.vm.value.notes).toEqual([])
  })

  it('names every visible source kind and starts on all sources', () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)

    expect(controller.vm.value.filters.source).toBe('all')
    expect(controller.vm.value.sourceOptions.map((option) => option.value)).toEqual([
      'all',
      'juya',
      'github',
    ])
  })
})

describe('history openChat', () => {
  it('reloads the transcript only when the chat is already on screen', () => {
    setActivePinia(createPinia())
    const sessions = useSessionsStore()
    const reopen = vi.spyOn(useThreadStore(), 'reopen').mockResolvedValue(undefined)
    const { openChat } = defaultHistoryDeps()

    openChat(chatSession('chat-1'), 15)
    expect(sessions.activeId).toBe('chat-1')
    expect(reopen).not.toHaveBeenCalled()

    openChat(chatSession('chat-1'), 15)
    expect(reopen).toHaveBeenCalledExactlyOnceWith('chat-1')
  })
})

describe('history scheduled digest focus', () => {
  it('leaves the caret in the composer on Start chat and focuses the digest on Continue chat', async () => {
    setActivePinia(createPinia())
    const focus = vi.spyOn(useThreadStore(), 'focusScheduledDigest')
    vi.spyOn(useThreadStore(), 'reopen').mockResolvedValue(undefined)
    const harness = makeHistory({
      search: async () =>
        resultOut({ matches: [{ ...MATCH, scheduled: true, scheduled_chat_id: null }] }),
    })
    const controller = createHistoryController({
      ...harness.deps,
      openChat: defaultHistoryDeps().openChat,
    })
    controller.setFilters({ text: 'kimi' })
    await harness.flush()
    const match = controller.vm.value.matches[0]!

    await expect(controller.startChat(match)).resolves.toBe(true)
    expect(useSessionsStore().activeId).toBe('chat-new')
    expect(focus).not.toHaveBeenCalled()

    await expect(controller.continueChat(match)).resolves.toBe(true)
    expect(focus).toHaveBeenCalledExactlyOnceWith('chat-new', 15)
  })
})

describe('history scheduled chat', () => {
  async function openScheduled(chatId: string | null, options: HarnessOptions = {}) {
    const scheduled: HistorySearchMatchOut = {
      ...MATCH,
      scheduled: true,
      scheduled_chat_id: chatId,
    }
    const harness = makeHistory({
      search: async () => resultOut({ matches: [scheduled] }),
      ...options,
    })
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'kimi' })
    await harness.flush()
    const match = controller.vm.value.matches[0]!
    controller.open(match)
    await harness.settle()
    return { harness, controller, match }
  }

  it('starts a chat, opens it, and then offers Continue chat', async () => {
    const { harness, controller, match } = await openScheduled(null)
    expect(controller.vm.value.opened?.chat?.chatId).toBeNull()

    await expect(controller.startChat(match)).resolves.toBe(true)

    expect(harness.chats.started).toEqual([15])
    expect(harness.chats.opened).toEqual([['chat-new', 15]])
    expect(controller.vm.value.opened?.chat?.chatId).toBe('chat-new')
    expect(controller.vm.value.matches[0]?.scheduledChatId).toBe('chat-new')
  })

  it('continues the existing chat without starting another, naming it', async () => {
    const { harness, controller, match } = await openScheduled('chat-1')
    expect(controller.vm.value.opened?.chat?.title).toBe('Scheduled digest for 2026-09-16')

    await expect(controller.continueChat(match)).resolves.toBe(true)

    expect(harness.chats.started).toEqual([])
    expect(harness.chats.opened).toEqual([['chat-1', 15]])
  })

  it('offers Start chat again when the chat was deleted elsewhere', async () => {
    const { harness, controller, match } = await openScheduled('chat-1', {
      findChat: async () => null,
    })

    await expect(controller.continueChat(match)).resolves.toBe(false)

    expect(harness.chats.opened).toEqual([])
    expect(harness.chats.deletedCount).toBe(1)
    expect(controller.vm.value.opened?.chat?.chatId).toBeNull()
    expect(controller.vm.value.matches[0]?.scheduledChatId).toBeNull()
    expect(controller.vm.value.opened?.chat?.error).toContain('deleted')
  })

  it('keeps Continue chat and reports a failed lookup', async () => {
    const { harness, controller, match } = await openScheduled('chat-1', {
      findChat: async () => {
        throw new Error('offline')
      },
    })

    await expect(controller.continueChat(match)).resolves.toBe(false)

    expect(harness.chats.opened).toEqual([])
    expect(controller.vm.value.opened?.chat?.chatId).toBe('chat-1')
    expect(controller.vm.value.opened?.chat?.error).toBe('offline')
    expect(controller.vm.value.opened?.chat?.pending).toBe(false)
  })

  it('ignores a second click while the chat is being created', async () => {
    let release: (value: { session_id: string; created: boolean }) => void = () => undefined
    const { harness, controller, match } = await openScheduled(null, {
      startChat: () =>
        new Promise((resolve) => {
          release = resolve
        }),
    })

    const first = controller.startChat(match)
    expect(controller.vm.value.opened?.chat?.pending).toBe(true)
    await expect(controller.startChat(match)).resolves.toBe(false)
    release({ session_id: 'chat-new', created: true })
    await first

    expect(harness.chats.started).toEqual([15])
    expect(controller.vm.value.opened?.chat?.pending).toBe(false)
  })

  it('has no chat actions for an ordinary result', async () => {
    const harness = makeHistory()
    const controller = createHistoryController(harness.deps)
    controller.setFilters({ text: 'kimi' })
    await harness.flush()
    controller.open(controller.vm.value.matches[0]!)

    expect(controller.vm.value.opened?.chat).toBeUndefined()
  })
})
