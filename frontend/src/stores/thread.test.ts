import { describe, expect, it, vi } from 'vitest'

import type { MessageOut, RequestOut, SessionOut } from '@/api/generated/types.gen'
import { createRequestLifecycle, type LifecycleDeps } from '@/api/lifecycle'
import type { SseEvent } from '@/api/sse'
import { clockLabel, createThreadController, PENDING_MESSAGE_ID, type MessagePage, type ThreadDeps } from '@/stores/thread'
import { toMessageVm } from '@/vm/session'

function deferred<T = void>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

function events(list: SseEvent[]): AsyncIterable<SseEvent> {
  return (async function* generate() {
    for (const event of list) {
      yield event
    }
  })()
}

/** Resolve once `predicate` holds, so tests never depend on a fixed number of ticks. */
async function waitFor(predicate: () => boolean): Promise<void> {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (predicate()) {
      return
    }
    await new Promise((resolve) => {
      setTimeout(resolve, 0)
    })
  }
  throw new Error('condition was never reached')
}

function message(overrides: Partial<MessageOut> = {}): MessageOut {
  return {
    id: 1,
    session_id: 's1',
    sequence: 1,
    role: 'user',
    content: 'What shipped this week?',
    run_id: null,
    created_at: '2026-10-01T20:04:00Z',
    digest_id: null,
    warnings: [],
    digest: null,
    ...overrides,
  }
}

function sessionOut(overrides: Partial<SessionOut> = {}): SessionOut {
  return {
    id: 's1',
    title: 'Open models & agent tools',
    connector_names: ['juya', 'github'],
    items_per_source: 5,
    created_at: '2026-10-01T20:00:00Z',
    updated_at: '2026-10-01T20:04:00Z',
    digest_count: 1,
    active_request_id: null,
    ...overrides,
  }
}

function requestOut(overrides: Partial<RequestOut> = {}): RequestOut {
  return {
    id: 'r1',
    session_id: 's1',
    status: 'active',
    user_message_id: 1,
    assistant_message_id: null,
    run_id: null,
    error_code: null,
    error_message: null,
    started_at: '2026-10-01T20:14:00Z',
    completed_at: null,
    ...overrides,
  }
}

const started: SseEvent = { event: 'started', data: { request_id: 'r1', user_message_id: 1 } }

function progress(
  stage: string,
  source: string,
  status: 'running' | 'done' | 'failed',
  count: number | null = null,
): SseEvent {
  return { event: 'progress', data: { stage, source, status, count } }
}

/** Local clock label for a fixed time of day, so stamped labels are predictable. */
function at(hour: number, minute: number, second: number): Date {
  return new Date(2026, 9, 1, hour, minute, second)
}

interface StoreOptions {
  post?: LifecycleDeps['post']
  continueJuya?: LifecycleDeps['continueJuya']
  getRequest?: LifecycleDeps['getRequest']
  loadMessages?: (
    sessionId: string,
    cursor?: string | null,
  ) => Promise<MessageOut[] | MessagePage>
  schedule?: ThreadDeps['schedule']
  now?: () => Date
  onSessionChanged?: ThreadDeps['onSessionChanged']
  confirmJuya?: ThreadDeps['confirmJuya']
}

function makeStore(options: StoreOptions = {}) {
  const reloads: string[] = []
  const lifecycle = createRequestLifecycle({
    post: options.post ?? (async () => events([])),
    continueJuya: options.continueJuya,
    getRequest: options.getRequest ?? (async () => requestOut()),
    cancel: async () => 202,
    reloadMessages: async (sessionId) => {
      reloads.push(sessionId)
    },
    sleep: async () => undefined,
    backoffMs: [1],
  })
  const controller = createThreadController({
    // Most tests stub one page of rows; a page object carries a cursor as well. The
    // stub is called with the cursor only when the store asked for one.
    loadMessages: async (sessionId, cursor) => {
      const load = options.loadMessages ?? (async () => [])
      const page = await (cursor === undefined ? load(sessionId) : load(sessionId, cursor))
      return Array.isArray(page) ? { messages: page, nextCursor: null } : page
    },
    lifecycle,
    now: options.now ?? (() => at(20, 14, 1)),
    schedule: options.schedule ?? (() => undefined),
    onSessionChanged: options.onSessionChanged,
    confirmJuya: options.confirmJuya ?? (async () => undefined),
  })
  return { controller, lifecycle, reloads }
}

/** The sources a send carries, as the composer passes them to the thread. */
const SENT_SOURCES = { names: ['juya', 'github'], perSource: 5 }

describe('thread store session loading', () => {
  it('does not resume a request that only waits for the Juya confirmation', async () => {
    const store = makeStore({
      loadMessages: async () => [
        message({
          juya_confirmation: {
            story_count: 25,
            issue: '2026-06-16',
            issue_number: 'juya-rss-1',
          },
        }),
      ],
    })

    await store.controller.openSession(sessionOut({ active_request_id: 'r1' }))

    expect(store.controller.snapshot.value.state).toBe('idle')
    expect(store.controller.alert.value).toBeNull()
  })

  it('continues a confirmed Juya request as a streamed run', async () => {
    const gate = deferred()
    const confirms: string[] = []
    const store = makeStore({
      post: async () =>
        events([
          started,
          { event: 'done', data: { request_id: 'r1', message_id: 1, run_id: null, path: 'juya_confirmation' } },
        ]),
      continueJuya: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling juya…', 'juya', 'running')
          await gate.promise
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: 9, path: 'digest' },
          }
        })(),
      loadMessages: async () => [
        message({
          juya_confirmation: {
            story_count: 25,
            issue: '2026-06-16',
            issue_number: 'juya-rss-1',
          },
        }),
      ],
      confirmJuya: async (_sessionId, _requestId, action) => {
        confirms.push(action)
      },
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Digest juya all', SENT_SOURCES)
    await store.lifecycle.send('s1', { content: 'Digest juya all' })
    expect(store.controller.visibleMessages.value.some((item) => item.juyaConfirm)).toBe(true)

    const continuing = store.controller.confirmJuya(1, 'continue')
    await waitFor(() => store.controller.snapshot.value.progress.length === 1)

    expect(store.controller.snapshot.value.state).toBe('streaming')
    expect(store.controller.snapshot.value.requestId).toBe('r1')
    expect(store.controller.visibleMessages.value.some((item) => item.juyaConfirm)).toBe(false)

    gate.resolve()
    await continuing

    expect(store.controller.snapshot.value.state).toBe('succeeded')
    expect(confirms).toEqual([])
  })

  it('cancels a pending Juya confirmation without starting a run', async () => {
    const confirms: string[] = []
    const store = makeStore({
      post: async () =>
        events([
          started,
          { event: 'done', data: { request_id: 'r1', message_id: 1, run_id: null, path: 'juya_confirmation' } },
        ]),
      confirmJuya: async (_sessionId, _requestId, action) => {
        confirms.push(action)
      },
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Digest juya all', SENT_SOURCES)
    await store.lifecycle.send('s1', { content: 'Digest juya all', client_request_id: 'c1' })

    await store.controller.confirmJuya(1, 'cancel')

    expect(confirms).toEqual(['cancel'])
    expect(store.controller.snapshot.value.state).not.toBe('streaming')
  })

  it('forgets what this page sent once a Juya confirmation is answered', async () => {
    const store = makeStore({
      post: async () =>
        events([
          started,
          { event: 'done', data: { request_id: 'r1', message_id: 1, run_id: null, path: 'juya_confirmation' } },
        ]),
      confirmJuya: async () => {},
      loadMessages: async () => [message({ id: 2, sequence: 2, role: 'user', content: 'Hi' })],
    })
    await store.controller.openSession(sessionOut())
    const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, {
      kind: 'research',
      ref,
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: null,
      continuationOf: null,
    })
    await store.lifecycle.send('s1', { content: 'Can it run?', client_request_id: 'c1' })

    await store.controller.confirmJuya(1, 'cancel')

    expect(store.controller.recovery()).toBeNull()
  })

  it('marks the conversation opening only for the load that opens it', async () => {
    const gate = deferred<MessageOut[]>()
    let opened = false
    let seenWhileReloading: boolean | null = null
    const store = makeStore({
      loadMessages: async () => {
        if (!opened) {
          opened = true
          return gate.promise
        }
        seenWhileReloading = store.controller.opening.value
        return []
      },
      post: async () =>
        (async function* generate() {
          yield started
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: 9, path: 'digest' },
          }
        })(),
    })

    const opening = store.controller.openSession(sessionOut())
    expect(store.controller.opening.value).toBe(true)
    gate.resolve([])
    await opening
    expect(store.controller.opening.value).toBe(false)

    await store.lifecycle.send('s1', { content: 'What shipped?' })
    expect(seenWhileReloading).toBe(false)
    expect(store.controller.opening.value).toBe(false)
  })

  it('retries a failed load without dropping messages already on screen', async () => {    let fail = false
    const store = makeStore({
      loadMessages: async () => {
        if (fail) {
          throw new Error('backend down')
        }
        return [message({ id: 1, sequence: 1, content: 'Kept' })]
      },
    })
    await store.controller.openSession(sessionOut())

    fail = true
    await store.controller.retryLoad()

    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['Kept'])
    expect(store.controller.loadError.value).toBe('backend down')

    fail = false
    await store.controller.retryLoad()

    expect(store.controller.loadError.value).toBeNull()
    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['Kept'])
  })

  it('renders a loaded page in reading order and resumes an active request', async () => {
    const store = makeStore({
      loadMessages: async () => [
        message({ id: 3, sequence: 3, role: 'assistant', content: 'Third' }),
        message({ id: 1, sequence: 1, content: 'First' }),
        message({ id: 2, sequence: 2, role: 'assistant', content: 'Second' }),
      ],
      getRequest: async () => requestOut({ status: 'succeeded' }),
    })

    await store.controller.openSession(sessionOut({ active_request_id: 'r1' }))

    expect(store.controller.messages.value.map((item) => item.text)).toEqual([
      'First',
      'Second',
      'Third',
    ])
    expect(store.reloads).toEqual(['s1'])
    expect(store.controller.snapshot.value.state).toBe('succeeded')
    // The reconnected dwell keeps the card up for one beat before the reload lands.
    expect(store.controller.run.value?.reconnect?.ok).toBe(true)
  })

  it('shows the research card when reopening a session with an active research request', async () => {
    const poll = deferred<RequestOut>()
    const startedAt = '2026-10-01T20:10:00Z'
    const store = makeStore({
      loadMessages: async () => [
        message({
          id: 1,
          sequence: 1,
          content: 'Research item 3: can it run?',
          created_at: startedAt,
          research_request: {
            kind: 'research',
            target: { digest_id: 15, display_rank: 3 },
            question: 'Can it run?',
            retrieves: true,
            language: 'en',
            continues_message_id: null,
            record_request_id: 'req-1',
          },
        }),
      ],
      getRequest: async () => poll.promise,
    })
    void store.controller.openSession(sessionOut({ active_request_id: 'r1' }))
    await waitFor(() => store.controller.snapshot.value.state === 'reconnecting')

    expect(store.controller.run.value?.mode).toBe('research')
    expect(store.controller.run.value?.research?.ref).toEqual({
      digestId: 15,
      rank: 3,
      title: '#3',
      lang: 'en',
    })
    // The request row's creation time is the start when this page did not send it.
    expect(store.controller.run.value?.research?.startedAtMs).toBe(Date.parse(startedAt))
    expect(store.controller.run.value?.startedAt).toBe(
      clockLabel(new Date(Date.parse(startedAt))),
    )

    // Leaving and coming back resumes the same request and shows the same card.
    await store.controller.openSession(sessionOut({ id: 's2' }))
    void store.controller.openSession(sessionOut({ id: 's1', active_request_id: 'r1' }))
    await waitFor(
      () =>
        store.controller.session.value?.id === 's1' &&
        store.controller.snapshot.value.state === 'reconnecting',
    )
    expect(store.controller.run.value?.mode).toBe('research')

    poll.resolve(requestOut({ status: 'succeeded' }))
    await waitFor(() => store.controller.snapshot.value.state === 'succeeded')
  })

  it('makes no request for a conversation that is not open', async () => {
    let loads = 0
    const store = makeStore({
      loadMessages: async () => {
        loads += 1
        return []
      },
    })

    await store.controller.openSession(null)

    expect(loads).toBe(0)
    expect(store.controller.snapshot.value.state).toBe('idle')
  })
})

describe('thread store pending user message', () => {
  it('shows the message just sent until the reloaded transcript carries it', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling juya…', 'juya', 'running')
          await hold.promise
        })(),
    })
    await store.controller.openSession(sessionOut())

    store.controller.markUserSent('What shipped this week?', SENT_SOURCES)
    const sending = store.lifecycle.send('s1', { content: 'What shipped this week?' })
    await waitFor(() => store.controller.run.value !== null)

    expect(store.controller.visibleMessages.value.map((item) => item.text)).toEqual([
      'What shipped this week?',
    ])
    expect(store.controller.visibleMessages.value[0]?.kind).toBe('user')

    hold.resolve()
    await sending

    expect(store.controller.visibleMessages.value).toEqual([])
  })

  it('drops the pending message of a send the backend refused', async () => {
    const store = makeStore({ loadMessages: async () => [] })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Still there?', SENT_SOURCES)

    store.controller.discardPending()

    expect(store.controller.visibleMessages.value).toEqual([])
  })

  it('gives a research send its request and no source chips on the pending row', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          await hold.promise
        })(),
    })
    await store.controller.openSession(sessionOut())
    const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
    const research = {
      kind: 'research' as const,
      ref,
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: null,
      continuationOf: null,
    }

    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, research)

    const pending = store.controller.visibleMessages.value[0]
    expect(pending?.researchRequest).toEqual(research)
    expect(pending?.chips).toBeUndefined()
    hold.resolve()
  })

  it('shows the research card with its entry and client start time while it runs', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: { request_id: 'r1', user_message_id: 1, intent: 'research' },
          } satisfies SseEvent
          await hold.promise
        })(),
    })
    await store.controller.openSession(sessionOut())
    const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
    const research = {
      kind: 'research' as const,
      ref,
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: null,
      continuationOf: null,
    }

    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, research)
    const sending = store.lifecycle.send('s1', { content: 'Can it run?' })
    await waitFor(() => store.controller.run.value !== null)

    const run = store.controller.run.value
    expect(run?.mode).toBe('research')
    expect(run?.research).toEqual({
      ref,
      retrieves: true,
      lang: 'en',
      startedAtMs: at(20, 14, 1).getTime(),
    })
    expect(run?.startedAt).toBe('20:14:01')

    hold.resolve()
    await sending
  })

  it('takes the target of a typed research message from the row the backend saves', async () => {
    const hold = deferred()
    const rows: MessageOut[] = [
      message({
        id: 1,
        sequence: 1,
        content: 'Earlier question',
        research_request: {
          kind: 'research',
          target: { digest_id: 9, display_rank: 2 },
          question: 'Earlier question',
          retrieves: true,
          language: 'en',
          continues_message_id: null,
          record_request_id: 'req-old',
        },
      }),
    ]
    const store = makeStore({
      loadMessages: async () => [...rows],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: { request_id: 'r1', user_message_id: 42, intent: 'research' },
          } satisfies SseEvent
          await hold.promise
        })(),
    })
    await store.controller.openSession(sessionOut())
    // The server persisted the question before it reported `started`.
    rows.push(
      message({
        id: 42,
        sequence: 42,
        content: 'Research item 3: can it run?',
        research_request: {
          kind: 'research',
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          retrieves: true,
          language: 'en',
          continues_message_id: null,
          record_request_id: 'req-new',
        },
      }),
    )

    store.controller.markUserSent('Research item 3: can it run?', SENT_SOURCES)
    const sending = store.lifecycle.send('s1', { content: 'Research item 3: can it run?' })
    await waitFor(() => store.controller.run.value?.research?.ref != null)

    expect(store.controller.run.value?.research?.ref).toEqual({
      digestId: 15,
      rank: 3,
      title: '#3',
      lang: 'en',
    })
    const pending = store.controller.visibleMessages.value.at(-1)
    expect(pending?.researchRequest?.ref.digestId).toBe(15)
    expect(pending?.researchRequest?.question).toBe('Can it run?')
    // The loaded row from an earlier request is left as it was.
    expect(store.controller.messages.value[0]?.text).toBe('Earlier question')

    hold.resolve()
    await sending
  })

  it('keeps the research card until the reloaded transcript holds the reply', async () => {
    const gate = deferred()
    let loads = 0
    const store = makeStore({
      loadMessages: async () => {
        loads += 1
        if (loads >= 2) {
          await gate.promise
        }
        return []
      },
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: { request_id: 'r1', user_message_id: 1, intent: 'research' },
          } satisfies SseEvent
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: null, path: 'research' },
          } satisfies SseEvent
        })(),
    })
    await store.controller.openSession(sessionOut())
    const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
    const research = {
      kind: 'research' as const,
      ref,
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: 'req-1',
      continuationOf: null,
    }

    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, research)
    const sending = store.lifecycle.send('s1', { content: 'Can it run?' })
    await waitFor(() => store.controller.snapshot.value.state === 'succeeded')

    // The reply row has not loaded, so the card stands in for it.
    expect(store.controller.run.value?.mode).toBe('research')

    gate.resolve()
    await sending
    await waitFor(() => store.controller.run.value === null)

    // The question is not shown twice once the transcript holds it.
    expect(
      store.controller.visibleMessages.value.some(
        (item) => item.id === PENDING_MESSAGE_ID,
      ),
    ).toBe(false)
  })

  it('drops the pending message when another conversation is opened', async () => {
    const store = makeStore({ loadMessages: async () => [] })
    await store.controller.openSession(sessionOut())

    store.controller.markUserSent('What shipped this week?', SENT_SOURCES)
    expect(store.controller.visibleMessages.value).toHaveLength(1)

    await store.controller.openSession(sessionOut({ id: 's2' }))

    expect(store.controller.visibleMessages.value).toEqual([])
  })
})

describe('thread store saved research', () => {
  it('keeps a reloaded summary and drops a stale load from another conversation', async () => {
    let release: (page: MessageOut[]) => void = () => undefined
    const store = makeStore({
      loadMessages: (sessionId) =>
        sessionId === 's1'
          ? Promise.resolve([
              message({
                id: 8,
                sequence: 8,
                role: 'assistant',
                session_id: 's1',
                content: 'Saved research answer.',
                research: {
                  record_request_id: 'req-research',
                  stop_reason: 'retrieval_limit',
                  continuation_available: true,
                },
              }),
            ])
          : new Promise<MessageOut[]>((resolve) => {
              release = resolve
            }),
    })

    const opening = store.controller.openSession(sessionOut({ id: 's2' }))
    await store.controller.openSession(sessionOut())
    await vi.waitFor(() =>
      expect(store.controller.messages.value[0]?.research).toEqual({
        recordRequestId: 'req-research',
        stopReason: 'retrieval_limit',
        continuationAvailable: true,
      }),
    )

    release([
      message({
        id: 3,
        sequence: 3,
        role: 'assistant',
        session_id: 's2',
        content: 'Other conversation.',
        research: {
          record_request_id: 'other',
          stop_reason: 'model_stop',
          continuation_available: false,
        },
      }),
    ])
    await opening

    expect(store.controller.messages.value.map((item) => item.research?.recordRequestId)).toEqual([
      'req-research',
    ])
  })
})

describe('thread store sidebar refresh', () => {
  it('asks for a refreshed record once the run is under way and again when it settles', async () => {
    const gate = deferred()
    const onSessionChanged = vi.fn()
    const store = makeStore({
      onSessionChanged,
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          await gate.promise
          yield started
          yield progress('Done github: Found 3 github results.', 'github', 'done', 3)
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 4, run_id: 9, path: 'digest' },
          }
        })(),
    })

    await store.controller.openSession(sessionOut())
    onSessionChanged.mockClear()

    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    expect(store.controller.snapshot.value.state).toBe('streaming')
    // The server has no request row for this run yet, so there is nothing to pick up.
    expect(onSessionChanged).not.toHaveBeenCalled()

    gate.resolve()
    await sending

    expect(onSessionChanged).toHaveBeenCalledTimes(2)
  })

  it('asks for a refreshed record when a run is cancelled', async () => {
    const onSessionChanged = vi.fn()
    const store = makeStore({
      onSessionChanged,
      loadMessages: async () => [],
      post: async () =>
        events([
          started,
          {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'cancelled',
              message: 'The request was cancelled.',
              correlation_id: 'c1',
            },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    onSessionChanged.mockClear()

    await store.lifecycle.send('s1', { content: 'digest please' })

    expect(onSessionChanged).toHaveBeenCalledTimes(2)
  })
})

describe('thread store run ownership', () => {
  it('keeps a running request out of the conversation that is not running it', async () => {
    const hold = deferred()
    const poll = deferred<RequestOut>()
    const store = makeStore({
      loadMessages: async () => [],
      getRequest: async () => poll.promise,
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling github…', 'github', 'running')
          await hold.promise
        })(),
    })

    await store.controller.openSession(sessionOut({ id: 's1' }))
    const sending = store.lifecycle.send('s1', { content: 'what is new?' })
    await waitFor(() => store.controller.run.value !== null)

    // The other conversation shows neither the run card nor the busy state the
    // composer reads, so a request of its own can start while the first one runs.
    await store.controller.openSession(sessionOut({ id: 's2' }))

    expect(store.controller.run.value).toBeNull()
    expect(store.controller.snapshot.value.state).toBe('idle')

    // Coming back to the running conversation picks its request up again.
    void store.controller.openSession(sessionOut({ id: 's1', active_request_id: 'r1' }))
    await waitFor(() => store.controller.snapshot.value.state === 'reconnecting')

    expect(store.controller.run.value?.reconnect).not.toBeNull()

    poll.resolve(requestOut({ status: 'succeeded' }))
    hold.resolve()
    await sending
  })

  it('does not show another conversation the failure that ended while it was open', async () => {
    const gate = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          await gate.promise
          yield {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'workflow_error',
              message: 'Digest generation failed.',
              correlation_id: 'c1',
            },
          } satisfies SseEvent
        })(),
    })

    await store.controller.openSession(sessionOut({ id: 's1' }))
    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.snapshot.value.state === 'streaming')

    await store.controller.openSession(sessionOut({ id: 's2' }))
    gate.resolve()
    await sending

    expect(store.controller.alert.value).toBeNull()
  })

  it('confirms a Juya request with the open conversation\'s id, not another run\'s', async () => {
    const hold = deferred()
    const confirms: [string, string, string][] = []
    const continues: [string, string][] = []
    const store = makeStore({
      loadMessages: async () => [
        message({
          session_id: 's2',
          juya_confirmation: {
            story_count: 25,
            issue: '2026-06-16',
            issue_number: 'juya-rss-1',
          },
        }),
      ],
      post: async () =>
        (async function* generate() {
          yield started
          await hold.promise
        })(),
      continueJuya: async (sessionId, requestId) => {
        continues.push([sessionId, requestId])
        return events([
          { event: 'done', data: { request_id: requestId, message_id: 2, run_id: 9, path: 'digest' } },
        ])
      },
      confirmJuya: async (sessionId, requestId, action) => {
        confirms.push([sessionId, requestId, action])
      },
    })

    await store.controller.openSession(sessionOut({ id: 's1' }))
    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.snapshot.value.requestId === 'r1')

    await store.controller.openSession(sessionOut({ id: 's2', active_request_id: 'r2' }))

    await store.controller.confirmJuya(1, 'cancel')
    expect(confirms).toEqual([['s2', 'r2', 'cancel']])

    await store.controller.confirmJuya(1, 'continue')
    expect(continues).toEqual([['s2', 'r2']])

    hold.resolve()
    await sending
  })
})

describe('thread store exhausted polling', () => {
  it('offers to keep polling, and polls the request again when asked', async () => {
    const polls: string[] = []
    const store = makeStore({
      loadMessages: async () => [],
      post: async () => events([started]),
      getRequest: async (_sessionId, requestId) => {
        polls.push(requestId)
        return requestOut({ status: polls.length === 1 ? 'active' : 'succeeded' })
      },
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'digest please' })

    expect(store.controller.snapshot.value.state).toBe('failed')
    expect(store.controller.alert.value).toEqual({
      kind: 'failed',
      message: 'The request failed.',
      canRunAgain: true,
      canRetryPoll: true,
    })

    await store.controller.retryPoll()

    expect(polls).toEqual(['r1', 'r1'])
    expect(store.controller.snapshot.value.state).toBe('succeeded')
  })

  it('does not offer polling once the outcome is known', async () => {
    const store = makeStore({
      post: async () =>
        events([
          started,
          {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'workflow_error',
              message: 'Digest generation failed.',
              correlation_id: 'c1',
            },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'digest please' })

    expect(store.controller.alert.value?.canRetryPoll).toBeUndefined()
  })
})

describe('thread store requested outcomes', () => {
  it('shows the interrupted alert for a request that ended that way', async () => {
    const store = makeStore({
      loadMessages: async () => [],
      getRequest: async () => requestOut({ status: 'interrupted' }),
    })

    await store.controller.openSession(sessionOut({ active_request_id: 'r1' }))

    expect(store.controller.alert.value).toEqual({
      kind: 'interrupted',
      message: 'This request was interrupted by a restart',
      canRunAgain: true,
    })
  })
})

describe('thread store session sync', () => {
  it('takes a refreshed record into the live run without reloading the transcript', async () => {
    const hold = deferred()
    const loadMessages = vi.fn<ThreadDeps['loadMessages']>(async () => ({
      messages: [],
      nextCursor: null,
    }))
    const store = makeStore({
      loadMessages,
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling juya…', 'juya', 'running')
          await hold.promise
        })(),
    })
    await store.controller.openSession(sessionOut({ connector_names: ['juya', 'github'] }))
    const sending = store.lifecycle.send('s1', { content: 'what is new?' })
    await waitFor(() => store.controller.run.value !== null)
    loadMessages.mockClear()

    store.controller.syncSession(sessionOut({ connector_names: ['zhihu'] }))

    expect(store.controller.run.value?.steps.map((step) => step.source)).toEqual(['zhihu', 'juya'])
    expect(loadMessages).not.toHaveBeenCalled()

    hold.resolve()
    await sending
  })

  it('ignores a record for a conversation that is not open', async () => {
    const store = makeStore({ loadMessages: async () => [] })
    await store.controller.openSession(sessionOut({ connector_names: ['juya'] }))

    store.controller.syncSession(sessionOut({ id: 's2', connector_names: ['zhihu'] }))

    expect(store.controller.session.value?.connector_names).toEqual(['juya'])
  })
})

describe('thread store live run clocks', () => {  it('stamps the run start and each finished source from the local clock', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling github…', 'github', 'running')
          yield progress('Done github: Found 3 github results.', 'github', 'done', 3)
          await hold.promise
        })(),
    })

    await store.controller.openSession(sessionOut())
    const sending = store.lifecycle.send('s1', { content: 'what is new?' })
    await waitFor(() => store.controller.run.value !== null)

    const run = store.controller.run.value
    expect(run?.startedAt).toBe('20:14:01')
    expect(run?.steps.find((step) => step.source === 'github')).toMatchObject({
      status: 'done',
      count: 3,
      at: '20:14:01',
    })
    expect(run?.steps.find((step) => step.source === 'juya')?.at).toBeNull()

    hold.resolve()
    await sending
  })

  it('starts a new request with a fresh start clock', async () => {
    const firstHold = deferred()
    const secondHold = deferred()
    let current = at(20, 14, 1)
    let calls = 0
    const store = makeStore({
      now: () => current,
      post: async () => {
        calls += 1
        const hold = calls === 1 ? firstHold : secondHold
        return (async function* generate() {
          yield started
          yield progress('Calling github…', 'github', 'running')
          await hold.promise
        })()
      },
    })

    await store.controller.openSession(sessionOut())
    const first = store.lifecycle.send('s1', { content: 'first' })
    await waitFor(() => store.controller.run.value?.startedAt === '20:14:01')

    firstHold.resolve()
    await first

    current = at(20, 15, 30)
    const second = store.lifecycle.send('s1', { content: 'second' })
    await waitFor(() => store.controller.run.value?.startedAt === '20:15:30')

    expect(store.controller.run.value?.startedAt).toBe('20:15:30')
    secondHold.resolve()
    await second
  })

  it('reports a cancelled run with the clock it ended', async () => {
    let current = at(20, 14, 1)
    const store = makeStore({
      now: () => current,
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Calling github…', 'github', 'running')
          current = at(20, 14, 7)
          yield {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'cancelled',
              message: 'The request was cancelled.',
              correlation_id: 'c1',
            },
          } satisfies SseEvent
        })(),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'what is new?' })

    expect(store.controller.cancelled.value).toEqual({
      mode: 'digest',
      at: '20:14:07',
      done: 0,
      total: 2,
    })
    expect(store.controller.run.value).toBeNull()
    expect(store.controller.alert.value).toBeNull()
  })

  it('says no research record was saved when a live research run is cancelled', async () => {
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'cancelled',
              message: 'The request was cancelled.',
              correlation_id: 'c1',
            },
          } satisfies SseEvent
        })(),
    })
    await store.controller.openSession(sessionOut())
    const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, {
      kind: 'research',
      ref,
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: null,
      continuationOf: null,
    })

    await store.lifecycle.send('s1', { content: 'Can it run?' })

    expect(store.controller.cancelled.value).toMatchObject({
      research: { saved: false, lang: 'en' },
    })
  })

  it('surfaces a failed run as the safe alert with Run again', async () => {
    const store = makeStore({
      post: async () =>
        events([
          started,
          {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'workflow_error',
              message: 'Something went wrong.',
              correlation_id: 'c1',
            },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'what is new?' })

    expect(store.controller.alert.value).toEqual({
      kind: 'failed',
      message: 'Something went wrong.',
      canRunAgain: true,
    })
    expect(store.controller.run.value).toBeNull()
  })
})

describe('thread store transcript refresh', () => {
  it('reloads the transcript when the run reaches an outcome', async () => {
    let loads = 0
    const store = makeStore({
      loadMessages: async () => {
        loads += 1
        return [
          message({
            id: loads === 1 ? 1 : 4,
            sequence: loads === 1 ? 1 : 4,
            role: 'assistant',
            content: loads === 1 ? 'Before the digest' : 'Digest is here',
          }),
        ]
      },
      post: async () =>
        events([
          started,
          progress('Calling github…', 'github', 'running'),
          { event: 'done', data: { request_id: 'r1', message_id: 4, run_id: 9, path: 'digest' } },
        ]),
    })

    await store.controller.openSession(sessionOut())
    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['Before the digest'])

    await store.lifecycle.send('s1', { content: 'digest please' })

    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['Digest is here'])
    expect(store.controller.run.value).toBeNull()
  })

  it('does not repeat a cancelled reply that the transcript also carries', async () => {
    const store = makeStore({
      post: async () =>
        events([
          started,
          {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'cancelled',
              message: 'The request was cancelled.',
              correlation_id: 'c1',
            },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'digest please' })
    expect(store.controller.cancelled.value).not.toBeNull()

    // The reload lands with the terminal assistant row the backend persisted.
    store.controller.messages.value = [
      toMessageVm(
        message({ id: 1, sequence: 1, role: 'assistant', content: 'The request was cancelled.' }),
      ),
    ]

    expect(store.controller.visibleMessages.value).toEqual([])
    expect(store.controller.cancelled.value).not.toBeNull()
  })

  it('does not repeat the failed message that the transcript also carries', async () => {
    const store = makeStore({
      post: async () =>
        events([
          started,
          {
            event: 'error',
            data: {
              request_id: 'r1',
              code: 'workflow_error',
              message: 'Digest generation failed.',
              correlation_id: 'c1',
            },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'digest please' })
    expect(store.controller.alert.value?.message).toBe('Digest generation failed.')

    store.controller.messages.value = [
      toMessageVm(
        message({ id: 2, sequence: 2, role: 'assistant', content: 'Digest generation failed.' }),
      ),
    ]

    expect(store.controller.visibleMessages.value).toEqual([])
    expect(store.controller.alert.value).not.toBeNull()
  })
})

describe('thread store sent sources', () => {
  it('chips the question, then the row the backend persisted for it', async () => {
    const gate = deferred()
    const store = makeStore({
      loadMessages: async () => [
        message({ id: 1, sequence: 1, content: 'What shipped this week?' }),
      ],
      post: async () =>
        (async function* generate() {
          yield started
          await gate.promise
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: 9, path: 'digest' },
          }
        })(),
    })
    await store.controller.openSession(sessionOut())

    store.controller.markUserSent('What shipped this week?', SENT_SOURCES)

    const pending = store.controller.visibleMessages.value.find(
      (item) => item.id === PENDING_MESSAGE_ID,
    )
    expect(pending?.chips).toEqual({
      sources: [
        { kind: 'juya', label: 'Juya' },
        { kind: 'github', label: 'GitHub' },
      ],
      perSource: 5,
    })

    const sending = store.lifecycle.send('s1', { content: 'What shipped this week?' })
    await waitFor(() => store.controller.snapshot.value.requestId === 'r1')
    gate.resolve()
    await sending
    await waitFor(() => store.controller.visibleMessages.value.length === 1)

    // The reloaded row is the same question, so it keeps the chips of the send.
    expect(store.controller.visibleMessages.value[0]?.id).toBe(1)
    expect(store.controller.visibleMessages.value[0]?.chips?.perSource).toBe(5)
  })

  it('shows the resolved sources on the pending question while the run is live', async () => {
    const gate = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: {
              request_id: 'r1',
              user_message_id: 1,
              intent: 'digest',
              request: {
                sources: ['github'],
                per_source: 5,
                timeframe: null,
                topics: ['agent tooling'],
                language: null,
                audience: null,
              },
            },
          }
          await gate.promise
        })(),
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Trending tooling', { names: ['juya'], perSource: 10 })

    const sending = store.lifecycle.send('s1', { content: 'Trending tooling' })
    await waitFor(() => store.controller.snapshot.value.requestId === 'r1')

    const pending = store.controller.visibleMessages.value.find(
      (item) => item.id === PENDING_MESSAGE_ID,
    )
    expect(pending?.chips?.sources.map((source) => source.kind)).toEqual(['github'])
    expect(pending?.chips?.perSource).toBe(5)

    gate.resolve()
    await sending
  })

  it('drops the composer chips from the pending question when the run is not a digest', async () => {
    const gate = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: { request_id: 'r1', user_message_id: 1, intent: 'clarify', request: null },
          }
          await gate.promise
        })(),
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Tell me about Qwen', { names: ['juya'], perSource: 10 })

    const sending = store.lifecycle.send('s1', { content: 'Tell me about Qwen' })
    await waitFor(() => store.controller.snapshot.value.requestId === 'r1')

    const pending = store.controller.visibleMessages.value.find(
      (item) => item.id === PENDING_MESSAGE_ID,
    )
    expect(pending?.chips).toBeUndefined()

    gate.resolve()
    await sending
  })

  it('leaves a question that was already in the transcript plain', async () => {
    const store = makeStore({
      loadMessages: async () => [
        message({ id: 1, sequence: 1, content: 'Loaded from the server' }),
      ],
    })

    await store.controller.openSession(sessionOut())

    expect(store.controller.visibleMessages.value[0]?.chips).toBeUndefined()
  })

  it('keeps the chips when the conversation is opened again in this page session', async () => {
    const store = makeStore({
      loadMessages: async (sessionId) =>
        sessionId === 's1' ? [message({ id: 1, sequence: 1, content: 'Asked here' })] : [],
      post: async () =>
        (async function* generate() {
          yield started
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: 9, path: 'digest' },
          }
        })(),
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Asked here', { names: ['juya'], perSource: 5 })
    await store.lifecycle.send('s1', { content: 'Asked here' })

    await store.controller.openSession(sessionOut({ id: 's2' }))
    expect(store.controller.visibleMessages.value).toEqual([])

    await store.controller.openSession(sessionOut())

    expect(store.controller.visibleMessages.value[0]?.chips?.perSource).toBe(5)
  })
})

describe('thread store older messages', () => {
  it('keeps the cursor the loaded page carries', async () => {
    const store = makeStore({
      loadMessages: async () => ({ messages: [], nextCursor: 'older-1' }),
    })

    await store.controller.openSession(sessionOut())

    expect(store.controller.nextCursor.value).toBe('older-1')
  })

  it('prepends the older page in reading order without repeating a row', async () => {
    const asked: (string | null | undefined)[] = []
    const store = makeStore({
      loadMessages: async (_sessionId, cursor) => {
        asked.push(cursor)
        if (cursor === undefined || cursor === null) {
          return {
            messages: [
              message({ id: 3, sequence: 3, role: 'assistant', content: 'Newest' }),
              message({ id: 2, sequence: 2, content: 'Second' }),
            ],
            nextCursor: 'older-1',
          }
        }
        return {
          // The page boundary repeats the oldest row the first page carried.
          messages: [
            message({ id: 1, sequence: 1, content: 'First' }),
            message({ id: 2, sequence: 2, content: 'Second' }),
          ],
          nextCursor: null,
        }
      },
    })

    await store.controller.openSession(sessionOut())
    expect(store.controller.messages.value.map((item) => item.text)).toEqual([
      'Second',
      'Newest',
    ])

    await store.controller.loadOlder()

    expect(asked).toEqual([undefined, 'older-1'])
    expect(store.controller.messages.value.map((item) => item.text)).toEqual([
      'First',
      'Second',
      'Newest',
    ])
    expect(store.controller.nextCursor.value).toBeNull()
  })

  it('asks for nothing once the transcript is complete', async () => {
    const asked: (string | null | undefined)[] = []
    const store = makeStore({
      loadMessages: async (_sessionId, cursor) => {
        asked.push(cursor)
        return { messages: [], nextCursor: null }
      },
    })
    await store.controller.openSession(sessionOut())

    await store.controller.loadOlder()

    expect(asked).toEqual([undefined])
  })

  it('clears the paging error after a successful retry at the same cursor', async () => {
    const loadMessages = vi.fn<NonNullable<StoreOptions['loadMessages']>>()
      .mockResolvedValueOnce({ messages: [], nextCursor: 'older-1' })
      .mockRejectedValueOnce(new Error('Page failed'))
      .mockResolvedValueOnce({ messages: [], nextCursor: null })
    const { controller } = makeStore({ loadMessages })
    await controller.openSession(sessionOut())

    expect(await controller.loadOlder()).toEqual({ status: 'failed' })
    expect(controller.loadError.value).toBe('Page failed')
    expect(controller.nextCursor.value).toBe('older-1')
    expect(await controller.loadOlder()).toMatchObject({ status: 'loaded' })
    expect(loadMessages).toHaveBeenLastCalledWith('s1', 'older-1')
    expect(controller.loadError.value).toBeNull()
  })

  it('lets a replacement load finish opening even if the original load is still pending', async () => {
    const original = deferred<MessagePage>()
    const loadMessages = vi.fn<NonNullable<StoreOptions['loadMessages']>>()
      .mockReturnValueOnce(original.promise)
      .mockResolvedValueOnce({ messages: [], nextCursor: null })
    const { controller } = makeStore({ loadMessages })
    const opening = controller.openSession(sessionOut())
    expect(controller.opening.value).toBe(true)

    await controller.loadMessages('s1')
    expect(controller.opening.value).toBe(false)
    original.resolve({ messages: [message({ content: 'Old page' })], nextCursor: null })
    await opening
    expect(controller.messages.value).toEqual([])
  })

  it('ignores a reload for a different conversation without invalidating active paging', async () => {
    const older = deferred<MessagePage>()
    const loadMessages = vi.fn<NonNullable<StoreOptions['loadMessages']>>()
      .mockResolvedValueOnce({ messages: [], nextCursor: 'older-1' })
      .mockReturnValueOnce(older.promise)
      .mockResolvedValue({ messages: [], nextCursor: null })
    const { controller } = makeStore({ loadMessages })
    await controller.openSession(sessionOut())
    const paging = controller.loadOlder()

    await controller.loadMessages('previous-session')
    older.resolve({ messages: [message()], nextCursor: null })
    expect(await paging).toMatchObject({ status: 'loaded' })
    expect(loadMessages).toHaveBeenCalledTimes(2)
  })

  it('does not use the old cursor while a full transcript reload is pending', async () => {
    const reloaded = deferred<MessagePage>()
    const loadMessages = vi.fn<NonNullable<StoreOptions['loadMessages']>>()
      .mockResolvedValueOnce({ messages: [], nextCursor: 'old-cursor' })
      .mockReturnValueOnce(reloaded.promise)
      .mockResolvedValueOnce({ messages: [], nextCursor: null })
    const { controller } = makeStore({ loadMessages })
    await controller.openSession(sessionOut())
    const reloading = controller.loadMessages('s1')

    expect(await controller.loadOlder()).toEqual({ status: 'stale' })
    expect(loadMessages).toHaveBeenCalledTimes(2)

    reloaded.resolve({ messages: [], nextCursor: 'new-cursor' })
    await reloading
    await controller.loadOlder()
    expect(loadMessages).toHaveBeenLastCalledWith('s1', 'new-cursor')
  })

  it('drops a page that answers a transcript the session has since reloaded', async () => {
    const older = deferred<MessagePage>()
    const reloaded = deferred<MessagePage>()
    let firstLoad = true
    const store = makeStore({
      loadMessages: async (_sessionId, cursor) => {
        if (cursor === 'older-1') {
          return older.promise
        }
        if (firstLoad) {
          firstLoad = false
          return {
            messages: [message({ id: 2, sequence: 2, content: 'Newest' })],
            nextCursor: 'older-1',
          }
        }
        return reloaded.promise
      },
    })
    await store.controller.openSession(sessionOut())

    const paging = store.controller.loadOlder()
    const reloading = store.controller.loadMessages('s1')
    older.resolve({
      messages: [message({ id: 1, sequence: 1, content: 'Stale older' })],
      nextCursor: 'older-2',
    })
    expect(await paging).toEqual({ status: 'stale' })
    expect(store.controller.loadingOlder.value).toBe(true)

    reloaded.resolve({
      messages: [message({ id: 3, sequence: 3, content: 'Reloaded' })],
      nextCursor: null,
    })
    await reloading

    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['Reloaded'])
    expect(store.controller.nextCursor.value).toBeNull()
    expect(store.controller.loadingOlder.value).toBe(false)
    expect(store.controller.loading.value).toBe(false)
  })

  it('invalidates an outstanding page when closing the current transcript', async () => {
    const older = deferred<MessagePage>()
    const loadMessages = vi.fn<NonNullable<StoreOptions['loadMessages']>>()
      .mockResolvedValueOnce({ messages: [], nextCursor: 'older-1' })
      .mockReturnValueOnce(older.promise)
    const { controller } = makeStore({ loadMessages })
    await controller.openSession(sessionOut())
    const generation = controller.transcriptGeneration.value
    const paging = controller.loadOlder()

    await controller.openSession(null)
    expect(controller.transcriptGeneration.value).not.toBe(generation)
    expect(controller.loadingOlder.value).toBe(false)
    older.resolve({ messages: [message()], nextCursor: null })
    expect(await paging).toEqual({ status: 'stale' })
    expect(controller.messages.value).toEqual([])
  })

  it('drops an older page after leaving a session and opening it again', async () => {
    const older = deferred<MessagePage>()
    let loads = 0
    const store = makeStore({
      loadMessages: async (sessionId, cursor) => {
        if (cursor === 'older-1') {
          return older.promise
        }
        loads += 1
        return sessionId === 's1' && loads === 1
          ? { messages: [], nextCursor: 'older-1' }
          : { messages: [], nextCursor: null }
      },
    })
    await store.controller.openSession(sessionOut())

    const paging = store.controller.loadOlder()
    await store.controller.openSession(sessionOut({ id: 's2' }))
    await store.controller.openSession(sessionOut())
    older.resolve({
      messages: [message({ id: 9, sequence: 9, content: 'From the first visit' })],
      nextCursor: 'older-2',
    })

    expect(await paging).toEqual({ status: 'stale' })
    expect(store.controller.messages.value).toEqual([])
    expect(store.controller.nextCursor.value).toBeNull()
    expect(store.controller.loadingOlder.value).toBe(false)
  })

  it('lets a second caller await the same in-flight older page', async () => {
    const gate = deferred<MessagePage>()
    let fetches = 0
    const store = makeStore({
      loadMessages: async (_sessionId, cursor) => {
        if (cursor === undefined || cursor === null) {
          return { messages: [], nextCursor: 'older-1' }
        }
        fetches += 1
        return gate.promise
      },
    })
    await store.controller.openSession(sessionOut())

    const first = store.controller.loadOlder()
    const second = store.controller.loadOlder()
    gate.resolve({
      messages: [message({ id: 1, sequence: 1, content: 'First' })],
      nextCursor: null,
    })
    const [firstOutcome, secondOutcome] = await Promise.all([first, second])

    expect(fetches).toBe(1)
    expect(firstOutcome).toEqual({
      status: 'loaded',
      requestedCursor: 'older-1',
      nextCursor: null,
    })
    expect(secondOutcome).toEqual(firstOutcome)
    expect(store.controller.messages.value.map((item) => item.text)).toEqual(['First'])
  })

  it('drops the older page of a conversation that was left behind', async () => {
    const gate = deferred<MessagePage>()
    const store = makeStore({
      loadMessages: async (_sessionId, cursor) => {
        if (cursor === undefined || cursor === null) {
          return { messages: [], nextCursor: 'older-1' }
        }
        return gate.promise
      },
    })
    await store.controller.openSession(sessionOut())

    const loading = store.controller.loadOlder()
    await store.controller.openSession(sessionOut({ id: 's2' }))
    gate.resolve({ messages: [message({ id: 9, sequence: 9, content: 'Older' })], nextCursor: null })
    await loading

    expect(store.controller.messages.value).toEqual([])
  })
})

describe('thread store recovery', () => {
  const ref = { digestId: 15, rank: 3, title: '#3', lang: 'en' as const }
  const research = {
    kind: 'research' as const,
    ref,
    question: 'Can it run?',
    retrieves: true,
    recordRequestId: 'req-research',
    continuationOf: null,
  }

  function researchRow(id: number, kind: 'research' | 'read_more', content: string) {
    return message({
      id,
      sequence: id,
      role: 'user',
      content,
      research_request: {
        kind,
        target: { digest_id: 15, display_rank: 3 },
        question: 'Can it run?',
        retrieves: true,
        language: 'en',
        continues_message_id: null,
        record_request_id: 'req-research',
      },
    })
  }

  it('recovers the request of a reloaded session from its last user message', async () => {
    const store = makeStore({
      loadMessages: async () => [message({ id: 1, sequence: 1, role: 'user', content: 'Hi' }), researchRow(2, 'research', 'Can it run?')],
    })
    await store.controller.openSession(sessionOut())
    await waitFor(() => store.controller.messages.value.length > 0)

    expect(store.controller.recovery()).toEqual(research)
  })

  it('recovers a request just sent in this page before its row is loaded', async () => {
    const store = makeStore({ loadMessages: async () => [] })
    await store.controller.openSession(sessionOut())

    store.controller.markUserSent('Can it run?', SENT_SOURCES, ref, research)
    expect(store.controller.recovery()).toEqual(research)

    store.controller.markUserSent('Hello', SENT_SOURCES)
    expect(store.controller.recovery()).toBeNull()
  })

  it('recovers a persisted row by its message id', async () => {
    const store = makeStore({
      loadMessages: async () => [researchRow(4, 'research', 'Can it run?')],
    })
    await store.controller.openSession(sessionOut())
    await waitFor(() => store.controller.messages.value.length > 0)

    expect(store.controller.recovery(4)).toEqual(research)
    expect(store.controller.recovery(99)).toBeNull()
  })

  it('refills the draft from the last question, never from a read-more label', async () => {
    const store = makeStore({
      loadMessages: async () => [
        message({ id: 1, sequence: 1, role: 'user', content: 'Hello' }),
        researchRow(2, 'read_more', 'Refresh'),
      ],
    })
    await store.controller.openSession(sessionOut())
    await waitFor(() => store.controller.messages.value.length > 0)

    store.controller.runAgain()

    expect(store.controller.draft.value).toBe('Hello')
  })
})

describe('thread store run again', () => {
  it('refills the draft from the last user message without sending', async () => {
    const store = makeStore({
      loadMessages: async () => [
        message({ id: 1, sequence: 1, content: 'What shipped this week?' }),
        message({ id: 2, sequence: 2, role: 'assistant', content: 'A digest.' }),
      ],
    })

    await store.controller.openSession(sessionOut())
    store.controller.runAgain()

    expect(store.controller.draft.value).toBe('What shipped this week?')
    expect(store.controller.run.value).toBeNull()
  })
})

/** A follow-up answer: the streamed text, then the terminal `done` the store waits on. */
const followUpDelta: SseEvent = {
  event: 'delta',
  data: { text: 'Alpha beta gamma delta' },
}

const followUpDone: SseEvent = {
  event: 'done',
  data: { request_id: 'r1', message_id: 3, run_id: null, path: 'followup' },
}

/** The structured reply a digest run sends before it ends. */
const digestPayload: SseEvent = {
  event: 'digest',
  data: {
    run_id: 9,
    digest_id: 12,
    digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
    markdown: '# digest',
    warnings: [],
    errors: [],
  },
}

const digestDone: SseEvent = {
  event: 'done',
  data: { request_id: 'r1', message_id: 4, run_id: 9, path: 'digest' },
}

/** The row the backend persists for that digest. */
function persistedDigest(): MessageOut {
  return message({
    id: 4,
    sequence: 4,
    role: 'assistant',
    content: 'Digest generated.',
    run_id: 9,
    digest_id: 12,
    digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
  })
}

describe('thread store live digest', () => {
  it('shows the digest event while the run is still open', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Done github: Found 3 github results.', 'github', 'done', 3)
          yield digestPayload
          await hold.promise
          yield digestDone
        })(),
    })

    await store.controller.openSession(sessionOut())
    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.liveDigest.value !== null)

    expect(store.controller.snapshot.value.state).toBe('streaming')
    expect(store.controller.liveDigest.value?.ref).toBe('d12')
    expect(store.controller.liveDigest.value?.generatedAt).toBe('2026-10-01T20:04:00Z')

    hold.resolve()
    await sending
    await waitFor(() => store.controller.liveDigest.value === null)

    expect(store.controller.run.value).toBeNull()
  })

  it('counts the sources the run asked for, not the stored session preference', async () => {
    const hold = deferred()
    const startedRun: SseEvent = {
      event: 'started',
      data: {
        request_id: 'r2',
        user_message_id: 2,
        request: {
          sources: ['juya', 'openrouter'],
          per_source: null,
          counts: {},
          timeframe: null,
          windows: {},
          topics: [],
          language: null,
          audience: null,
        },
      },
    }
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield startedRun
          yield {
            event: 'digest',
            data: {
              ...digestPayload.data,
              digest: {
                generated_at: '2026-10-01T20:04:00Z',
                entries: [
                  {
                    source_kind: 'juya',
                    source_id: 'juya:1',
                    title: 'Juya story',
                    source_name: 'juya',
                    source_url: 'https://example.com/1',
                    summary: 's',
                    why_it_matters: 'w',
                    display_rank: 1,
                    follow_up_action: 'read',
                  },
                ],
              },
            },
          } as SseEvent
          await hold.promise
          yield digestDone
        })(),
    })

    await store.controller.openSession(sessionOut({ connector_names: ['juya', 'github'] }))
    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.liveDigest.value !== null)

    const live = store.controller.liveDigest.value
    expect(live?.sourcesTotal).toBe(2)
    expect(live?.warnings.map((warning) => warning.source)).toEqual(['openrouter'])

    hold.resolve()
    await sending
  })

  it('never shows the live digest and the persisted one at the same time', async () => {
    const store = makeStore({
      loadMessages: async () => [persistedDigest()],
      post: async () => events([started, digestPayload, digestDone]),
    })

    await store.controller.openSession(sessionOut())
    await store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.liveDigest.value === null)

    const digests = store.controller.visibleMessages.value.filter(
      (item) => item.kind === 'digest',
    )

    expect(digests).toHaveLength(1)
    expect(store.controller.liveDigest.value).toBeNull()
  })

  it('drops the live digest when another conversation is opened', async () => {
    const hold = deferred()
    const store = makeStore({
      loadMessages: async () => [],
      post: async () =>
        (async function* generate() {
          yield started
          yield progress('Done github: Found 3 github results.', 'github', 'done', 3)
          yield digestPayload
          await hold.promise
          yield digestDone
        })(),
    })

    await store.controller.openSession(sessionOut())
    const sending = store.lifecycle.send('s1', { content: 'digest please' })
    await waitFor(() => store.controller.liveDigest.value !== null)

    await store.controller.openSession(sessionOut({ id: 's2' }))

    expect(store.controller.liveDigest.value).toBeNull()

    hold.resolve()
    await sending
  })
})

describe('thread store streamed follow-up reply', () => {
  /** Run a follow-up through its stream and stop the moment it reaches the hold. */
  async function heldAfterFollowUp() {
    const gate = deferred()
    const loadMessages = vi.fn<ThreadDeps['loadMessages']>(async () => ({
      messages: [],
      nextCursor: null,
    }))
    const store = makeStore({
      loadMessages,
      post: async () =>
        (async function* generate() {
          yield started
          yield followUpDelta
          await gate.promise
          yield followUpDone
        })(),
    })

    await store.controller.openSession(sessionOut())
    loadMessages.mockClear()

    store.controller.markUserSent('Why is it quantized?', SENT_SOURCES)
    const sending = store.lifecycle.send('s1', { content: 'Why is it quantized?' })
    await waitFor(() => store.controller.run.value?.streamText === 'Alpha beta gamma delta')

    gate.resolve()
    await sending
    await waitFor(() => store.controller.run.value?.ended === true)

    return { controller: store.controller, loadMessages }
  }

  it('stays up with the pending question until the reveal catches up', async () => {
    const { controller, loadMessages } = await heldAfterFollowUp()

    expect(controller.run.value?.ended).toBe(true)
    expect(controller.run.value?.streamText).toBe('Alpha beta gamma delta')
    expect(loadMessages).not.toHaveBeenCalled()
    expect(controller.visibleMessages.value.map((item) => item.text)).toEqual([
      'Why is it quantized?',
    ])
  })

  it('takes the persisted row once the reveal catches up', async () => {
    const { controller, loadMessages } = await heldAfterFollowUp()

    controller.revealFinished()
    await waitFor(() => loadMessages.mock.calls.length > 0)

    expect(loadMessages).toHaveBeenCalledWith('s1')
    expect(controller.run.value).toBeNull()
    expect(controller.visibleMessages.value).toEqual([])
  })

  it('brings the finished reply back when the next question is sent mid-reveal', async () => {
    const gate = deferred()
    const stalled = deferred()
    let calls = 0
    const loadMessages = vi.fn<ThreadDeps['loadMessages']>(async () => ({
      messages: [],
      nextCursor: null,
    }))
    const store = makeStore({
      loadMessages,
      post: async () => {
        calls += 1
        if (calls > 1) {
          return (async function* generate() {
            yield started
            await stalled.promise
          })()
        }
        return (async function* generate() {
          yield started
          yield followUpDelta
          await gate.promise
          yield followUpDone
        })()
      },
    })

    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Why is it quantized?', SENT_SOURCES)
    const first = store.lifecycle.send('s1', { content: 'Why is it quantized?' })
    await waitFor(() => store.controller.run.value?.streamText === 'Alpha beta gamma delta')

    gate.resolve()
    await first
    expect(store.controller.run.value?.ended).toBe(true)

    loadMessages.mockClear()
    store.controller.markUserSent('One more thing', SENT_SOURCES)
    void store.lifecycle.send('s1', { content: 'One more thing' })
    await waitFor(() => loadMessages.mock.calls.length > 0)

    expect(loadMessages).toHaveBeenCalledWith('s1')
    expect(store.controller.visibleMessages.value.map((item) => item.text)).toEqual([
      'One more thing',
    ])
  })

  it('drops the hold when another conversation is opened', async () => {
    const { controller, loadMessages } = await heldAfterFollowUp()

    await controller.openSession(sessionOut({ id: 's2' }))
    loadMessages.mockClear()

    controller.revealFinished()
    await new Promise((resolve) => {
      setTimeout(resolve, 0)
    })

    expect(loadMessages).not.toHaveBeenCalled()
  })
})

describe('thread store streamed digest reply', () => {
  it('hands the transcript over as soon as the run succeeds', async () => {
    const loadMessages = vi.fn<ThreadDeps['loadMessages']>(async () => ({
      messages: [],
      nextCursor: null,
    }))
    const store = makeStore({
      loadMessages,
      post: async () =>
        events([
          started,
          progress('Done github: Found 3 github results.', 'github', 'done', 3),
          {
            event: 'done',
            data: { request_id: 'r1', message_id: 4, run_id: 9, path: 'digest' },
          },
        ]),
    })

    await store.controller.openSession(sessionOut())
    loadMessages.mockClear()

    store.controller.markUserSent('Digest please', SENT_SOURCES)
    await store.lifecycle.send('s1', { content: 'Digest please' })
    await waitFor(() => loadMessages.mock.calls.length > 0)

    expect(loadMessages).toHaveBeenCalledWith('s1')
    expect(store.controller.run.value).toBeNull()
    expect(store.controller.visibleMessages.value).toEqual([])
  })
})

  it('shows the resolved sources the backend ran, not the composer guess', async () => {
    const store = makeStore({
      loadMessages: async () => [message({ id: 1, sequence: 1, content: 'Trending tooling' })],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: {
              request_id: 'r1',
              user_message_id: 1,
              intent: 'digest',
              request: {
                sources: ['github'],
                per_source: 5,
                timeframe: null,
                topics: ['agent tooling'],
                language: null,
                audience: null,
              },
            },
          }
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: 9, path: 'digest' },
          }
        })(),
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Trending tooling', { names: ['juya'], perSource: 10 })

    await store.lifecycle.send('s1', { content: 'Trending tooling' })

    const chips = store.controller.visibleMessages.value[0]?.chips
    expect(chips?.sources.map((source) => source.kind)).toEqual(['github'])
    expect(chips?.perSource).toBe(5)
  })

  it('drops the composer chips when the message did not start a digest', async () => {
    const store = makeStore({
      loadMessages: async () => [message({ id: 1, sequence: 1, content: 'Tell me about Qwen' })],
      post: async () =>
        (async function* generate() {
          yield {
            event: 'started',
            data: { request_id: 'r1', user_message_id: 1, intent: 'clarify', request: null },
          }
          yield { event: 'delta', data: { text: 'Recent updates or an explanation?' } }
          yield {
            event: 'done',
            data: { request_id: 'r1', message_id: 2, run_id: null, path: 'clarify' },
          }
        })(),
    })
    await store.controller.openSession(sessionOut())
    store.controller.markUserSent('Tell me about Qwen', { names: ['juya'], perSource: 10 })

    await store.lifecycle.send('s1', { content: 'Tell me about Qwen' })

    expect(store.controller.visibleMessages.value[0]?.chips).toBeUndefined()
  })

describe('thread store scheduled digest context', () => {
  const entries: never[] = []
  const scheduledRow = message({
    id: 2,
    sequence: 2,
    role: 'assistant',
    digest_id: 9,
    digest: {
      generated_at: '2026-09-16T08:00:00Z',
      scheduled_for: '2026-09-16T08:00:00Z',
      collected_at: '2026-09-16T08:00:00Z',
      entries,
    },
  })
  const newerRow = message({
    id: 4,
    sequence: 4,
    role: 'assistant',
    digest_id: 16,
    digest: { generated_at: '2026-09-17T10:00:00Z', entries },
  })

  async function opened(rows: MessageOut[]) {
    const store = makeStore({ loadMessages: async () => rows })
    await store.controller.openSession(sessionOut())
    return store.controller
  }

  it('names the newer digest that untargeted questions use', async () => {
    const controller = await opened([scheduledRow, newerRow])

    expect(controller.latestContextRef.value).toBe('d16')
  })

  it('has no notice while the scheduled digest is the latest, or in ordinary chats', async () => {
    expect((await opened([scheduledRow])).latestContextRef.value).toBeNull()
    expect((await opened([newerRow])).latestContextRef.value).toBeNull()
  })

  it('knows the scheduled digest before the earlier page is loaded', async () => {
    const controller = await opened([newerRow])

    controller.focusScheduledDigest('s1', 9)

    expect(controller.latestContextRef.value).toBe('d16')
  })

  it('knows the scheduled digest from the session after a reload, before its row loads', async () => {
    const store = makeStore({ loadMessages: async () => [newerRow] })
    await store.controller.openSession(sessionOut({ scheduled_digest_id: 9 }))

    expect(store.controller.latestContextRef.value).toBe('d16')
  })

  it('stays dismissed until the chat is continued again', async () => {
    const controller = await opened([scheduledRow, newerRow])

    controller.dismissContextNotice()
    expect(controller.latestContextRef.value).toBeNull()

    controller.focusScheduledDigest('s1', 9)
    expect(controller.latestContextRef.value).toBe('d16')
  })

  it('holds the focus request until that conversation has loaded', async () => {
    const store = makeStore({ loadMessages: async () => [scheduledRow, newerRow] })
    store.controller.focusScheduledDigest('s1', 9)
    expect(store.controller.scheduledFocus.value).toBeNull()

    await store.controller.openSession(sessionOut())

    expect(store.controller.scheduledFocus.value?.digestId).toBe(9)
    store.controller.clearScheduledFocus()
    expect(store.controller.scheduledFocus.value).toBeNull()
  })

  it('reopens the active chat to pick up a digest added elsewhere', async () => {
    let rows = [scheduledRow]
    const store = makeStore({ loadMessages: async () => rows })
    await store.controller.openSession(sessionOut())
    store.controller.draft.value = 'half typed'
    rows = [scheduledRow, newerRow]

    store.controller.focusScheduledDigest('s1', 9)
    await store.controller.reopen('s1')

    expect(store.controller.messages.value.map((item) => item.id)).toEqual([2, 4])
    expect(store.controller.latestContextRef.value).toBe('d16')
    expect(store.controller.scheduledFocus.value?.digestId).toBe(9)
    expect(store.controller.draft.value).toBe('half typed')
  })

  it('does not reload another chat, or one with a request running', async () => {
    const load = vi.fn(async () => [scheduledRow])
    const store = makeStore({ loadMessages: load })
    await store.controller.openSession(sessionOut())
    await store.controller.reopen('s2')
    expect(load).toHaveBeenCalledTimes(1)

    store.controller.markUserSent('hello', SENT_SOURCES)
    await store.controller.reopen('s1')

    expect(load).toHaveBeenCalledTimes(1)
    expect(store.controller.messages.value).toHaveLength(1)
  })

  it('does not reload a chat whose running request was resumed', async () => {
    const load = vi.fn(async () => [scheduledRow])
    const store = makeStore({
      loadMessages: load,
      getRequest: () => new Promise<RequestOut>(() => undefined),
    })
    void store.controller.openSession(sessionOut({ active_request_id: 'r1' }))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(store.controller.run.value).not.toBeNull()

    await store.controller.reopen('s1')

    expect(load).toHaveBeenCalledTimes(1)
    expect(store.controller.messages.value).toHaveLength(1)
  })

  it('leaves a first load that is still in flight alone', async () => {
    const page = deferred<MessageOut[]>()
    const load = vi.fn(() => page.promise)
    const store = makeStore({ loadMessages: load })
    const opening = store.controller.openSession(sessionOut())

    await store.controller.reopen('s1')
    page.resolve([scheduledRow])
    await opening

    expect(load).toHaveBeenCalledTimes(1)
  })

  it('shows Retry without stale rows when the reload fails, keeping the focus request', async () => {
    let failing = false
    const store = makeStore({
      loadMessages: async () => {
        if (failing) {
          throw new Error('offline')
        }
        return [scheduledRow]
      },
    })
    await store.controller.openSession(sessionOut())
    failing = true
    store.controller.focusScheduledDigest('s1', 9)

    await store.controller.reopen('s1')

    expect(store.controller.messages.value).toEqual([])
    expect(store.controller.loadError.value).toBe('offline')

    failing = false
    await store.controller.retryLoad()

    expect(store.controller.messages.value.map((item) => item.id)).toEqual([2])
    expect(store.controller.loadError.value).toBeNull()
    expect(store.controller.scheduledFocus.value?.digestId).toBe(9)
  })

  it('drops the focus request when another conversation is opened instead', async () => {
    const store = makeStore({ loadMessages: async () => [scheduledRow] })
    store.controller.focusScheduledDigest('s1', 9)

    await store.controller.openSession(sessionOut({ id: 's2' }))
    await store.controller.openSession(sessionOut())

    expect(store.controller.scheduledFocus.value).toBeNull()
  })
})
