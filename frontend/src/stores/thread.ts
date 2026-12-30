import { defineStore } from 'pinia'
import { computed, ref, shallowRef, type Ref } from 'vue'

import type { MessageOut, SessionOut } from '@/api/generated/types.gen'
import { postJuyaConfirmationApiV1SessionsSessionIdRequestsRequestIdJuyaConfirmationPost } from '@/api/generated/sdk.gen'
import { listMessagesApiV1SessionsSessionIdMessagesGet } from '@/api/generated/sdk.gen'
import {
  createRequestLifecycle,
  defaultLifecycleDeps,
  idleRequestSnapshot,
  type LifecycleState,
  type RequestLifecycle,
  type RequestSnapshot,
} from '@/api/lifecycle'
import { setupApiClient } from '@/api/setupClient'
import { prefersReducedMotion } from '@/lib/motion'
import { useSessionsStore } from '@/stores/sessions'
import { toDigestVm, type DigestVm } from '@/vm/digest'
import {
  toMessages,
  toRequestStateVm,
  toResolvedSourcesVm,
  toSentSourcesVm,
  type MessageVm,
  type RequestStateVm,
  type ResearchRequestVm,
  type SentSourcesInput,
  type SentSourcesVm,
} from '@/vm/session'
import type { RefVm } from '@/vm/types'
import {
  toCancelledVm,
  toRunVm,
  type CancelledVm,
  type RunProgress,
  type RunVm,
  type RunVmInput,
} from '@/vm/run'

/** How long the "Reconnected." banner stays before the reloaded messages replace it. */
const RECONNECTED_DWELL_MS = 1200

/** The banner's own collapse time, from the prototype's shut-then-clear step. */
const RECONNECT_COLLAPSE_MS = 340

/** The id the transcript renders for the message the user just sent. */
export const PENDING_MESSAGE_ID = -1

/** One page of the transcript: the rows, and the cursor for the page before it. */
export interface MessagePage {
  messages: MessageOut[]
  nextCursor: string | null
}

/** What one older-page request did, shared by every caller that awaited it. */
export type OlderPageResult =
  | { status: 'loaded'; requestedCursor: string; nextCursor: string | null }
  | { status: 'exhausted' }
  | { status: 'failed' }
  | { status: 'stale' }

/** Server calls and ambient services the thread store needs, injected for tests. */
export interface ThreadDeps {
  loadMessages(sessionId: string, cursor?: string | null): Promise<MessagePage>
  lifecycle: RequestLifecycle
  now(): Date
  schedule(handler: () => void, ms: number): void
  /**
   * Called when the server has changed something about the open session: the title
   * it assigned to the first message, its digest count, or the request it is running.
   */
  onSessionChanged?(): void
  confirmJuya(
    sessionId: string,
    requestId: string,
    action: 'continue' | 'cancel',
  ): Promise<void>
}

/** Production dependencies wired to the generated client and the request lifecycle. */
export function defaultThreadDeps(): ThreadDeps {
  setupApiClient()
  const sessions = useSessionsStore()
  return {
    async loadMessages(sessionId: string, cursor?: string | null): Promise<MessagePage> {
      const result = await listMessagesApiV1SessionsSessionIdMessagesGet({
        path: { session_id: sessionId },
        ...(cursor === undefined || cursor === null ? {} : { query: { cursor } }),
      })
      if (result.data === undefined) {
        throw new Error(`message list failed with status ${result.response?.status ?? 0}`)
      }
      return { messages: result.data.messages, nextCursor: result.data.next_cursor ?? null }
    },
    lifecycle: createRequestLifecycle(defaultLifecycleDeps()),
    async confirmJuya(sessionId, requestId, action): Promise<void> {
      await postJuyaConfirmationApiV1SessionsSessionIdRequestsRequestIdJuyaConfirmationPost({
        path: { session_id: sessionId, request_id: requestId },
        body: { action },
        throwOnError: true,
      })
    },
    now: () => new Date(),
    schedule: (handler, ms) => {
      setTimeout(handler, ms)
    },
    onSessionChanged: () => {
      void sessions.refreshSessions()
    },
  }
}

/** Terminal lifecycle states, which end a run and settle its outcome. */
function isTerminalState(state: LifecycleState): boolean {
  return state === 'succeeded' || state === 'failed' || state === 'cancelled'
}

/** `20:14:07` local clock label for the live run's times. */
export function clockLabel(date: Date): string {
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, '0'))
    .join(':')
}

/** Merge new API rows into the accumulated transcript, deduping by id. */
function mergeRawMessages(accumulated: MessageOut[], batch: MessageOut[]): MessageOut[] {
  const byId = new Map<number, MessageOut>()
  for (const message of accumulated) {
    byId.set(message.id, message)
  }
  for (const message of batch) {
    byId.set(message.id, message)
  }
  return [...byId.values()].sort((a, b) => a.sequence - b.sequence)
}

/** Reactive thread state: the transcript, the live run, and its terminal outcome. */
export function createThreadController(deps: ThreadDeps) {
  const messages = ref<MessageVm[]>([])
  /** All transcript rows loaded for this conversation, oldest-first by sequence. */
  const rawMessages = ref<MessageOut[]>([])
  const loading = ref(false)
  /** True only while the transcript for a newly opened conversation is loading. */
  const opening = ref(false)
  const loadingOlder = ref(false)
  /** Changes when loaded rows and their paging cursor are replaced or discarded. */
  const transcriptGeneration = ref(0)
  let olderPage: Promise<OlderPageResult> | null = null
  /** The cursor for the page before the oldest row on screen, or null at the start. */
  const nextCursor = ref<string | null>(null)
  const loadError = ref<string | null>(null)
  const session = shallowRef<SessionOut | null>(null)
  const draft = ref('')
  const pendingUser = ref<{
    text: string
    chips: SentSourcesVm | null
    ref?: RefVm | null
    researchRequest?: ResearchRequestVm
  } | null>(null)
  const freshIds = ref<number[]>([])
  /**
   * The research request this page last sent: undefined until a send happens in
   * this conversation, null when that send was not research. It names a live
   * outcome whose row is not loaded yet.
   */
  const sentResearch = ref<ResearchRequestVm | null | undefined>(undefined)
  const rawSnapshot = shallowRef<RequestSnapshot>(deps.lifecycle.state)
  const progressTimes = ref<string[]>([])
  const startedAt = ref<string | null>(null)
  /** When this page started the run, in epoch milliseconds; null once reopened. */
  const activatedAtMs = ref<number | null>(null)
  const droppedAt = ref<string | null>(null)
  const endedAt = ref<string | null>(null)
  const reconnected = ref(false)
  const reconnectLeaving = ref(false)

  /**
   * The digest a run is streaming. It stands in for the reply between the `digest`
   * event and the reload that brings the row the backend persisted for it.
   */
  const liveDigest = ref<DigestVm | null>(null)

  /**
   * The sources of every question sent during this page session, by the id the
   * backend gave its row. Chips belong to those questions alone, so nothing that
   * was loaded from the server on its own has them.
   */
  const sentSources = ref<Map<number, SentSourcesVm>>(new Map())

  /** The scheduled digest behind each chat reached from history, by session id. */
  const scheduledChats = ref(new Map<string, number>())
  /** Chats whose latest-context notice the reader closed. */
  const dismissedNotices = ref(new Set<string>())
  const focusRequest = ref<{ sessionId: string; digestId: number; token: number } | null>(null)
  let focusToken = 0

  /** Continue chat: show this digest once that conversation's rows are on screen. */
  function focusScheduledDigest(sessionId: string, digestId: number): void {
    scheduledChats.value = new Map(scheduledChats.value).set(sessionId, digestId)
    const dismissed = new Set(dismissedNotices.value)
    dismissed.delete(sessionId)
    dismissedNotices.value = dismissed
    focusToken += 1
    focusRequest.value = { sessionId, digestId, token: focusToken }
  }

  function clearScheduledFocus(): void {
    focusRequest.value = null
  }

  const scheduledFocus = computed(() => {
    const request = focusRequest.value
    return request === null || request.sessionId !== session.value?.id || loading.value
      ? null
      : request
  })

  /**
   * The digest untargeted questions use, when it is not the scheduled digest this
   * chat was started from. Null otherwise, and in ordinary conversations.
   */
  const latestContextRef = computed<string | null>(() => {
    const sessionId = session.value?.id
    if (sessionId === undefined || dismissedNotices.value.has(sessionId)) {
      return null
    }
    const scheduled =
      messages.value.find((message) => message.digest?.schedule !== undefined)?.digest
        ?.digestId ??
      scheduledChats.value.get(sessionId) ??
      session.value?.scheduled_digest_id ??
      undefined
    const latest =
      liveDigest.value?.digestId ??
      [...messages.value]
        .reverse()
        .find((message) => message.kind === 'digest' && message.digest?.digestId != null)?.digest
        ?.digestId
    return scheduled === undefined || latest === undefined || latest === scheduled
      ? null
      : `d${latest}`
  })

  function dismissContextNotice(): void {
    const sessionId = session.value?.id
    if (sessionId !== undefined) {
      dismissedNotices.value = new Set(dismissedNotices.value).add(sessionId)
    }
  }

  const clock =() => clockLabel(deps.now())

  /**
   * True when a run belongs to the conversation that is open.
   *
   * A request belongs to the conversation it was sent from, so another conversation
   * shows neither its card nor its outcome, and can start a request of its own.
   */
  function ownsRun(next: RequestSnapshot): boolean {
    if (next.sessionId === null) {
      return true
    }
    return next.sessionId === (session.value?.id ?? null)
  }

  /** The open conversation's run. Another conversation's run reads as idle. */
  const snapshot = computed<RequestSnapshot>(() =>
    ownsRun(rawSnapshot.value) ? rawSnapshot.value : idleRequestSnapshot(),
  )

  /** True while a finished reply's reveal is still catching up in the live slot. */
  const holding = ref(false)

  /** Drop the ambient clocks that belong to the previous request. */
  function resetRunClocks(): void {
    progressTimes.value = []
    startedAt.value = null
    activatedAtMs.value = null
    droppedAt.value = null
    endedAt.value = null
    reconnected.value = false
    reconnectLeaving.value = false
    liveDigest.value = null
  }

  deps.lifecycle.subscribe((next) => {
    const previous = rawSnapshot.value
    const active = next.state === 'streaming' || next.state === 'reconnecting'
    // A run's clocks follow the conversation it was sent from; the sidebar refresh
    // follows it anywhere, because the list reports every conversation's request.
    const sameRun = previous.sessionId === next.sessionId
    const wasActive =
      sameRun && (previous.state === 'streaming' || previous.state === 'reconnecting')
    const settled = !active && wasActive && isTerminalState(next.state)
    if (next.state === 'streaming' && previous.requestId === null && next.requestId !== null) {
      // The server now holds this conversation's request row, so the sidebar can pick
      // up the title it assigned and show that the conversation is running.
      deps.onSessionChanged?.()
    }
    if (settled) {
      // The settled run carries the new digest count and no active request.
      deps.onSessionChanged?.()
    }
    if (ownsRun(next)) {
      if (active && !wasActive) {
        if (holding.value) {
          // A new question arrived while the last reply was still typing itself out.
          // Bring its persisted row back instead of leaving a hole in the transcript,
          // and leave the pending row alone: it now stands in for the new question.
          holding.value = false
          const heldSession = session.value?.id
          if (heldSession !== undefined) {
            void loadMessages(heldSession)
          }
        }
        resetRunClocks()
        startedAt.value = next.state === 'streaming' ? clock() : null
        activatedAtMs.value = next.state === 'streaming' ? deps.now().getTime() : null
      }
      if (
        next.userMessageId !== null &&
        next.userMessageId !== previous.userMessageId &&
        pendingUser.value !== null
      ) {
        // The row the backend persisted for the question keeps the chips of what the
        // run actually resolved to, which can differ from the composer's selection.
        const nextSources = new Map(sentSources.value)
        let chips: SentSourcesVm | null
        if (next.intent !== null && next.intent !== 'digest') {
          nextSources.delete(next.userMessageId)
          chips = null
        } else if (next.request !== null) {
          chips = toResolvedSourcesVm(next.request)
          nextSources.set(next.userMessageId, chips)
        } else {
          chips = pendingUser.value.chips
          if (chips === null) {
            nextSources.delete(next.userMessageId)
          } else {
            nextSources.set(next.userMessageId, chips)
          }
        }
        sentSources.value = nextSources
        pendingUser.value = { ...pendingUser.value, chips }
      }
      if (
        next.userMessageId !== null &&
        next.userMessageId !== previous.userMessageId &&
        pendingUser.value !== null &&
        pendingUser.value.researchRequest === undefined &&
        (next.intent === 'research' || next.intent === 'research_followup')
      ) {
        // The backend found a research target for a typed message; its saved row
        // carries the entry, which the pending row has no way to know on its own.
        void adoptResearchRow(next.userMessageId)
      }
      if (next.digest !== null) {
        // The `digest` event is the reply: show it now rather than waiting for `done`
        // and the reload that follows it.
        liveDigest.value = toDigestVm({
          digest: next.digest.digest,
          digestId: next.digest.digest_id,
          warnings: next.digest.warnings,
          // What this run asked for; the stored session preference may differ.
          connectorNames: next.request?.sources ?? null,
        })
      }
      if (next.progress.length > progressTimes.value.length) {
        const added = next.progress.length - progressTimes.value.length
        progressTimes.value = [
          ...progressTimes.value,
          ...Array.from({ length: added }, () => clock()),
        ]
      }
      if (next.state === 'reconnecting' && previous.state !== 'reconnecting') {
        droppedAt.value = clock()
      }
      if (next.state === 'cancelled' && previous.state !== 'cancelled') {
        endedAt.value = clock()
      }
      if (sameRun && previous.state === 'reconnecting' && next.state === 'succeeded') {
        reconnected.value = true
        reconnectLeaving.value = false
        // The banner collapses a beat before the reconnect is dropped, as the
        // prototype's shut-then-clear step does. With reduced motion it vanishes
        // whole at the end of the dwell instead.
        const lead = prefersReducedMotion()
          ? RECONNECTED_DWELL_MS
          : RECONNECTED_DWELL_MS - RECONNECT_COLLAPSE_MS
        const dwellSession = session.value?.id ?? null
        deps.schedule(() => {
          if ((session.value?.id ?? null) !== dwellSession) {
            return
          }
          reconnectLeaving.value = true
        }, lead)
        deps.schedule(() => {
          if ((session.value?.id ?? null) !== dwellSession) {
            return
          }
          reconnectLeaving.value = false
          reconnected.value = false
        }, RECONNECTED_DWELL_MS)
      }
      if (active) {
        reconnected.value = false
        reconnectLeaving.value = false
      }
      // The backend persists its own terminal row; refresh so the digest reply lands.
      if (settled) {
        // A follow-up reply types itself out, and the server finishes sending it long
        // before the reveal catches up, so the live reply keeps the slot until then.
        const live = next.state === 'succeeded' ? toRunVm(runInput(next, true)) : null
        if (live?.mode === 'followup') {
          holding.value = true
        } else if (live?.mode === 'research') {
          void settleResearch()
        } else {
          settleRun()
        }
      }
    }
    rawSnapshot.value = next
  })

  /**
   * Take the row the backend persisted for the finished request, and stop standing
   * in for it with the pending question. Held back while a reveal is still running.
   */
  async function settleRun(): Promise<void> {
    holding.value = false
    pendingUser.value = null
    const sessionId = session.value?.id
    if (sessionId !== undefined) {
      await loadMessages(sessionId, { markFresh: true })
    }
    // The reloaded transcript carries the digest now, so the live copy stands down.
    liveDigest.value = null
  }

  /**
   * A research run ended with no streamed reply to reveal, so its card stands in
   * for the reply until the reloaded transcript carries that row.
   */
  async function settleResearch(): Promise<void> {
    holding.value = true
    const held = pendingUser.value
    const sessionId = session.value?.id
    if (sessionId !== undefined) {
      await loadMessages(sessionId, { markFresh: true })
    }
    if (pendingUser.value !== held) {
      // Another question was sent while this reload was in flight; that send owns
      // the pending row and the live slot now.
      return
    }
    pendingUser.value = null
    holding.value = false
  }

  /** The live reply's reveal caught up, so the transcript can take the row over. */
  function revealFinished(): void {
    if (!holding.value) {
      return
    }
    settleRun()
  }

  /**
   * When the running request started, in epoch milliseconds: this page's own send
   * clock, else the request row's creation time, else unknown.
   */
  function runStartedAtMs(current: RequestSnapshot): number | null {
    if (activatedAtMs.value !== null) {
      return activatedAtMs.value
    }
    const id = current.userMessageId
    const row =
      id === null
        ? undefined
        : messages.value.find((message) => message.id === id)
    // A resumed request only learns its user message row once it settles, so the
    // last user row stands in for it until then.
    const source =
      row ?? [...messages.value].reverse().find((message) => message.kind === 'user')
    const parsed = source === undefined ? Number.NaN : Date.parse(source.createdAt)
    return Number.isNaN(parsed) ? null : parsed
  }

  function runInput(
    current: RequestSnapshot = snapshot.value,
    holds = holding.value,
  ): RunVmInput {
    const progress: RunProgress[] = current.progress.map((event, index) => ({
      stage: event.stage,
      source: event.source ?? null,
      status: event.status ?? null,
      count: event.count ?? null,
      at: progressTimes.value[index] ?? null,
    }))
    const startedAtMs = runStartedAtMs(current)
    return {
      state: current.state,
      progress,
      text: current.text,
      attempt: current.attempt,
      nextDelayMs: current.nextDelayMs,
      selectedSources: session.value?.connector_names ?? null,
      startedAt: startedAtMs === null ? startedAt.value : clockLabel(new Date(startedAtMs)),
      droppedAt: droppedAt.value,
      endedAt: endedAt.value,
      reconnected: reconnected.value,
      reconnectLeaving: reconnectLeaving.value,
      holding: holds,
      intent: current.intent,
      researchRequest: liveOrigin(current),
      startedAtMs,
    }
  }

  const run = computed<RunVm | null>(() => toRunVm(runInput()))
  /** A cancelled research run says what it left unchanged, from the request it belongs to. */
  const cancelled = computed<CancelledVm | null>(() => {
    const view = toCancelledVm(runInput())
    const origin = view === null ? null : liveOrigin()
    if (view === null || origin === null) {
      return view
    }
    return {
      ...view,
      research: { saved: !origin.retrieves, lang: origin.ref.lang ?? 'en' },
    }
  })

  /** A run owns the conversation while its stream is open or being polled. */
  const runActive = computed(() => {
    const state = snapshot.value.state
    return state === 'streaming' || state === 'reconnecting'
  })

  /**
   * The live outcome occupies the last reply slot. The row the backend persists for
   * the same outcome reloads into the transcript, so hide that copy while the live
   * one is up rather than rendering the outcome twice.
   */
  const visibleMessages = computed<MessageVm[]>(() => {
    const pending =
      pendingUser.value === null
        ? []
        : [
            {
              id: PENDING_MESSAGE_ID,
              sequence: PENDING_MESSAGE_ID,
              kind: 'user' as const,
              text: pendingUser.value.text,
              createdAt: '',
              ...(pendingUser.value.chips === null
                ? {}
                : { chips: pendingUser.value.chips }),
              ...(pendingUser.value.ref !== undefined && pendingUser.value.ref !== null
                ? { ref: pendingUser.value.ref }
                : {}),
              ...(pendingUser.value.researchRequest === undefined
                ? {}
                : { researchRequest: pendingUser.value.researchRequest }),
              warnings: [],
            },
          ]
    const cancelledOutcome = cancelled.value !== null
    const outcome = cancelledOutcome ? null : (alert.value?.message ?? null)
    const digestRef = liveDigest.value?.ref ?? null
    const rows = messages.value.map(withChips).map(withoutAnsweredConfirm).filter((item) => {
      if (cancelledOutcome && item.kind === 'cancelled') {
        return false
      }
      if (outcome !== null && item.text === outcome) {
        return false
      }
      return !(digestRef !== null && item.digest?.ref === digestRef)
    })
    return [...rows, ...pending]
  })

  /**
   * Once its run is live, the confirmation has been answered: the run card takes the
   * panel's place until the reload brings the row back without it.
   */
  function withoutAnsweredConfirm(message: MessageVm): MessageVm {
    if (!runActive.value || message.juyaConfirm === undefined) {
      return message
    }
    const { juyaConfirm: _answered, ...rest } = message
    return rest
  }

  /**
   * Give the pending row the request the backend saved for a typed research
   * message, so the card can name the entry before the reply lands.
   */
  function adoptResearchRow(userMessageId: number): void {
    const sessionId = session.value?.id
    const held = pendingUser.value
    if (sessionId === undefined || held === null) {
      return
    }
    void (async () => {
      try {
        const page = await deps.loadMessages(sessionId)
        if (
          (session.value?.id ?? null) !== sessionId ||
          pendingUser.value !== held ||
          held.researchRequest !== undefined
        ) {
          return
        }
        const mapped = toMessages(mergeRawMessages(rawMessages.value, page.messages))
        const request = mapped.find((item) => item.id === userMessageId)?.researchRequest
        if (request === undefined) {
          return
        }
        sentResearch.value = request
        pendingUser.value = { ...held, researchRequest: request, ref: request.ref }
      } catch {
        // The card stands without a target; the settle reload can still link it.
      }
    })()
  }

  /** A question sent in this page session carries the sources it was sent with. */
  function withChips(message: MessageVm): MessageVm {
    if (message.kind !== 'user') {
      return message
    }
    const chips = sentSources.value.get(message.id)
    return chips === undefined ? message : { ...message, chips }
  }

  /**
   * A failed run shows the safe message with Run again. `interrupted` arrives as a
   * `failed` state, so the durable status picks the alert copy. While the outcome is
   * unknown the alert also offers to poll the request again.
   */
  const alert = computed<RequestStateVm | null>(() => {
    const current = snapshot.value
    if (current.state !== 'failed') {
      return null
    }
    return toRequestStateVm({
      status: current.terminalStatus ?? 'failed',
      error_code: current.error?.code ?? null,
      error_message: current.error?.message ?? null,
      canRetryPoll: current.terminalStatus === null && current.requestId !== null,
    })
  })

  /**
   * Load the transcript. A reload after a run marks the rows it adds as fresh so
   * the reveal animation plays for the reply that just landed; opening a
   * conversation shows it still.
   */
  async function loadMessages(
    sessionId: string,
    options: { markFresh?: boolean; opening?: boolean } = {},
  ): Promise<void> {
    if (session.value?.id !== sessionId) {
      return
    }
    const generation = ++transcriptGeneration.value
    olderPage = null
    loading.value = true
    // Block paging (and disable the manual button) while replacing the cursor.
    loadingOlder.value = true
    if (options.opening === true) {
      opening.value = true
    }
    loadError.value = null
    try {
      const page = await deps.loadMessages(sessionId)
      // The user may have opened another conversation, or reloaded this one, while
      // this page was in flight. Either one owns the transcript now.
      if ((session.value?.id ?? null) !== sessionId || generation !== transcriptGeneration.value) {
        return
      }
      rawMessages.value = mergeRawMessages([], page.messages)
      const next = toMessages(rawMessages.value)
      const known = new Set(messages.value.map((message) => message.id))
      messages.value = next
      nextCursor.value = page.nextCursor
      freshIds.value =
        options.markFresh === true
          ? next
              .filter((message) => message.kind !== 'user' && !known.has(message.id))
              .map((message) => message.id)
          : []
    } catch (caught) {
      if ((session.value?.id ?? null) === sessionId && generation === transcriptGeneration.value) {
        loadError.value =
          caught instanceof Error ? caught.message : 'Failed to load this conversation'
      }
    } finally {
      if (generation === transcriptGeneration.value) {
        loading.value = false
        opening.value = false
        loadingOlder.value = false
      }
    }
  }

  /**
   * Load the page before the oldest row on screen and put it in front. Rows the
   * transcript already carries are dropped, since a page boundary can repeat one.
   * A caller that arrives while that page is already in flight gets the same result.
   */
  function loadOlder(): Promise<OlderPageResult> {
    if (loading.value) {
      return Promise.resolve({ status: 'stale' })
    }
    if (olderPage !== null) {
      return olderPage
    }
    const cursor = nextCursor.value
    const sessionId = session.value?.id
    if (cursor === null || sessionId === undefined) {
      return Promise.resolve({ status: 'exhausted' })
    }
    const generation = transcriptGeneration.value
    loadingOlder.value = true
    olderPage = fetchOlderPage(sessionId, cursor, generation).finally(() => {
      if (generation === transcriptGeneration.value) {
        olderPage = null
        loadingOlder.value = false
      }
    })
    return olderPage
  }

  async function fetchOlderPage(
    sessionId: string,
    cursor: string,
    generation: number,
  ): Promise<OlderPageResult> {
    try {
      const page = await deps.loadMessages(sessionId, cursor)
      if ((session.value?.id ?? null) !== sessionId || generation !== transcriptGeneration.value) {
        return { status: 'stale' }
      }
      nextCursor.value = page.nextCursor
      const known = new Set(rawMessages.value.map((message) => message.id))
      const olderRaw = page.messages.filter((message) => !known.has(message.id))
      rawMessages.value = mergeRawMessages(rawMessages.value, olderRaw)
      messages.value = toMessages(rawMessages.value)
      loadError.value = null
      return { status: 'loaded', requestedCursor: cursor, nextCursor: page.nextCursor }
    } catch (caught) {
      const current =
        (session.value?.id ?? null) === sessionId && generation === transcriptGeneration.value
      if (current) {
        loadError.value =
          caught instanceof Error ? caught.message : 'Failed to load this conversation'
      }
      return current ? { status: 'failed' } : { status: 'stale' }
    }
  }

  /**
   * Open one conversation. A session with an active request resumes straight into
   * the reconnecting state, as the spec requires after a page reload.
   */
  async function openSession(next: SessionOut | null): Promise<void> {
    const sameSession = next !== null && session.value?.id === next.id
    session.value = next
    if (sameSession) {
      return
    }
    if (focusRequest.value !== null && focusRequest.value.sessionId !== next?.id) {
      focusRequest.value = null
    }
    messages.value = []
    rawMessages.value = []
    loadError.value = null
    draft.value = ''
    pendingUser.value = null
    sentResearch.value = undefined
    resetRunClocks()
    freshIds.value = []
    nextCursor.value = null
    // A digest that was streaming in the conversation being left behind belongs to
    // it, not to this one.
    liveDigest.value = null
    // A reply that was still typing out in the conversation being left behind is
    // gone with it; its transcript reloads from the server on its own.
    holding.value = false
    if (next === null) {
      transcriptGeneration.value += 1
      olderPage = null
      loading.value = false
      loadingOlder.value = false
      opening.value = false
      return
    }
    await loadMessages(next.id, { opening: true })
    const active = next.active_request_id ?? null
    // A request that only waits for the Juya confirmation has no stream to rejoin;
    // the transcript already shows the panel, so resuming would poll it into a
    // failure over a healthy confirmation.
    const awaitingConfirmation = messages.value.some((item) => item.juyaConfirm !== undefined)
    if (active !== null && !awaitingConfirmation) {
      await deps.lifecycle.resume(next.id, active, reopenedIntent(messages.value))
    }
  }

  /**
   * The intent of the request this transcript last sent: the last user row's
   * research request, which the backend projected onto it. Null when that row is
   * not research (or is not loaded).
   */
  function reopenedIntent(rows: MessageVm[]): string | null {
    const last = rows.at(-1)
    const request = last?.kind === 'user' ? last.researchRequest : undefined
    if (request === undefined) {
      return null
    }
    return request.kind === 'saved_question' ? 'research_followup' : 'research'
  }

  /**
   * Take a refreshed record for the conversation that is open. The sidebar reloads
   * the list after a run or a preference save, and the run card reads its sources
   * from here; the transcript and the live run themselves stay as they are.
   */
  function syncSession(next: SessionOut | null): void {
    if (next === null || session.value?.id !== next.id) {
      return
    }
    session.value = next
  }

  /** Load the open conversation again after a failed load. */
  async function retryLoad(): Promise<void> {
    const sessionId = session.value?.id
    if (sessionId === undefined) {
      return
    }
    await loadMessages(sessionId, { opening: true })
  }

  /**
   * Load the open conversation from the start again, for rows added elsewhere. A
   * conversation that is still opening, or has a request running, is left alone.
   */
  async function reopen(sessionId: string): Promise<void> {
    if (
      session.value?.id !== sessionId ||
      opening.value ||
      run.value !== null ||
      pendingUser.value !== null
    ) {
      return
    }
    // Cleared first, so a failed load shows Retry rather than rows that are out of date.
    messages.value = []
    rawMessages.value = []
    nextCursor.value = null
    await loadMessages(sessionId, { opening: true })
  }

  /** "Run again" refills the composer; it never resends by itself. */
  function runAgain(): void {
    // A read-more or re-answer row reads as its action, so its label stays out of the draft.
    const last = [...messages.value]
      .reverse()
      .find(
        (message) =>
          message.kind === 'user' &&
          message.researchRequest?.kind !== 'read_more' &&
          message.researchRequest?.kind !== 'reanswer',
      )
    draft.value = last?.text ?? ''
  }

  /**
   * The research request a live outcome belongs to: the sent row once it is loaded,
   * else what this page sent, else the last user row after a reload.
   */
  function liveOrigin(current: RequestSnapshot = snapshot.value): ResearchRequestVm | null {
    const userMessageId = current.userMessageId
    if (userMessageId !== null) {
      const row = messages.value.find((message) => message.id === userMessageId)
      if (row !== undefined) {
        return row.researchRequest ?? null
      }
    }
    if (sentResearch.value !== undefined) {
      return sentResearch.value
    }
    const last = [...messages.value].reverse().find((message) => message.kind === 'user')
    return last?.researchRequest ?? null
  }

  /**
   * The research request Run again or Try again repeats. With a message id it is that
   * row's request; without one it is the request of the live outcome. Null when the
   * request was not research.
   */
  function recovery(messageId?: number): ResearchRequestVm | null {
    if (messageId !== undefined) {
      return messages.value.find((message) => message.id === messageId)?.researchRequest ?? null
    }
    return liveOrigin()
  }

  /**
   * Poll the request once more after the attempts ran out. The server may still be
   * running it, and the outcome is what ends the alert.
   */
  async function retryPoll(): Promise<void> {
    const requestId = snapshot.value.requestId
    const sessionId = session.value?.id
    if (requestId === null || sessionId === undefined) {
      return
    }
    await deps.lifecycle.resume(sessionId, requestId, snapshot.value.intent)
  }

  /**
   * The message the user just sent, with the sources it goes out with. It stands in
   * for the row the backend persists until the terminal reload brings that row back
   * with the reply.
   */
  /**
   * Answer a pending large Juya request. Continue resumes the same request;
   * cancel stores the cancellation. Either way the transcript reloads.
   */
  async function confirmJuya(
    messageId: number,
    action: 'continue' | 'cancel',
  ): Promise<void> {
    const current = session.value
    const sessionId = current?.id
    const requestId = snapshot.value.requestId ?? current?.active_request_id ?? null
    if (sessionId === undefined || requestId === null || messageId < 0) {
      return
    }
    // The confirmed request is answered, so what this page sent no longer names it.
    sentResearch.value = undefined
    if (action === 'continue') {
      // Continue streams the digest, so the run card, progress and Cancel all work.
      // A stale panel means the request already moved on; the reload says how.
      try {
        await deps.lifecycle.continueJuya(sessionId, requestId)
      } catch {
        // The transcript below is the source of truth.
      }
    } else {
      await deps.confirmJuya(sessionId, requestId, action)
    }
    await loadMessages(sessionId)
  }

  function markUserSent(
    text: string,
    sources: SentSourcesInput,
    ref?: RefVm | null,
    research?: ResearchRequestVm,
  ): void {
    sentResearch.value = research ?? null
    // A research request reads no connector, so its row carries no source chips.
    pendingUser.value = {
      text,
      chips: research === undefined ? toSentSourcesVm(sources) : null,
      ...(ref !== undefined ? { ref } : {}),
      ...(research === undefined ? {} : { researchRequest: research }),
    }
  }

  /** The backend refused the last send, so nothing it showed was saved. */
  function discardPending(): void {
    pendingUser.value = null
    sentResearch.value = undefined
  }

  return {
    messages: messages as Ref<MessageVm[]>,
    visibleMessages,
    freshIds,
    loading,
    opening,
    loadingOlder,
    nextCursor,
    transcriptGeneration,
    loadError,
    session,
    draft,
    snapshot,
    run,
    cancelled,
    alert,
    liveDigest,
    lifecycle: deps.lifecycle,
    loadMessages,
    loadOlder,
    openSession,
    retryLoad,
    reopen,
    syncSession,
    runAgain,
    recovery,
    retryPoll,
    markUserSent,
    discardPending,
    confirmJuya,
    revealFinished,
    scheduledFocus,
    focusScheduledDigest,
    clearScheduledFocus,
    latestContextRef,
    dismissContextNotice,
  }
}

export type ThreadController = ReturnType<typeof createThreadController>

export const useThreadStore = defineStore('thread', () =>
  createThreadController(defaultThreadDeps()),
)
