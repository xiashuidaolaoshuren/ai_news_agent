import type {
  DigestPayload,
  PostMessageBody,
  ProgressPayload,
  RequestOut,
  ResolvedRequestOut,
} from '@/api/generated/types.gen'
import {
  cancelRequestApiV1SessionsSessionIdRequestsRequestIdCancelPost,
  getRequestStatusApiV1SessionsSessionIdRequestsRequestIdGet,
  listMessagesApiV1SessionsSessionIdMessagesGet,
} from '@/api/generated/sdk.gen'
import type { SseEvent } from '@/api/sse'
import { SseHttpError, continueJuyaStream, postMessageStream } from '@/api/sse'
import { setupApiClient } from '@/api/setupClient'

/** Lifecycle states from the web frontend spec. */
export type LifecycleState =
  | 'idle'
  | 'streaming'
  | 'reconnecting'
  | 'succeeded'
  | 'failed'
  | 'cancelled'

/** Blocking 409 detail codes returned before a stream starts. */
export type BlockedCode = 'session_busy' | 'request_in_progress'

/** Durable request status once the run reaches an outcome. */
export type TerminalStatus = 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

/** Why a run ended badly: the backend's code plus the safe message for the alert. */
export interface FailurePayload {
  code: string
  message: string
}

export interface RequestSnapshot {
  state: LifecycleState
  requestId: string | null
  /** The conversation this run was sent from, so a thread can claim it. */
  sessionId: string | null
  /** The row the backend persisted for the question, once the run has started. */
  userMessageId: number | null
  /** What the interpreted message will do, once the backend has decided. */
  intent: string | null
  /** The options a digest run was resolved with, when it started one. */
  request: ResolvedRequestOut | null
  text: string
  progress: ProgressPayload[]
  digest: DigestPayload | null
  error: FailurePayload | null
  attempt: number
  nextDelayMs: number | null
  blocked: BlockedCode | null
  /** Terminal request status, so an interruption is distinguishable from a failure. */
  terminalStatus: TerminalStatus | null
}

export interface LifecycleDeps {
  post(sessionId: string, body: PostMessageBody): Promise<AsyncIterable<SseEvent>>
  /** Continue a pending Juya confirmation; it streams the same chat events. */
  continueJuya?(sessionId: string, requestId: string): Promise<AsyncIterable<SseEvent>>
  getRequest(sessionId: string, requestId: string): Promise<RequestOut>
  cancel(sessionId: string, requestId: string): Promise<number>
  reloadMessages(sessionId: string): Promise<unknown>
  sleep(ms: number): Promise<void>
  backoffMs?: number[]
}

export interface RequestLifecycle {
  readonly state: RequestSnapshot
  send(sessionId: string, body: PostMessageBody): Promise<void>
  continueJuya(sessionId: string, requestId: string): Promise<void>
  cancel(): Promise<void>
  resume(sessionId: string, requestId: string, intent?: string | null): Promise<void>
  subscribe(listener: (snapshot: RequestSnapshot) => void): () => void
}

const DEFAULT_BACKOFF_MS = [1000, 2000, 4000, 8000, 16000]

/** No run: what the lifecycle starts from, and what a thread shows for another run's owner. */
export function idleRequestSnapshot(): RequestSnapshot {
  return {
    state: 'idle',
    requestId: null,
    sessionId: null,
    userMessageId: null,
    intent: null,
    request: null,
    text: '',
    progress: [],
    digest: null,
    error: null,
    attempt: 0,
    nextDelayMs: null,
    blocked: null,
    terminalStatus: null,
  }
}

function isTerminal(state: LifecycleState): boolean {
  return state === 'succeeded' || state === 'failed' || state === 'cancelled'
}

/** Narrow a durable request status to the terminal statuses the UI models. */
function toTerminalStatus(status: string): TerminalStatus | null {
  return status === 'succeeded' ||
    status === 'failed' ||
    status === 'cancelled' ||
    status === 'interrupted'
    ? status
    : null
}

function isBlockedCode(code: string | null): code is BlockedCode {
  return code === 'session_busy' || code === 'request_in_progress'
}

/** Own the request state machine for one conversation. */
export function createRequestLifecycle(deps: LifecycleDeps): RequestLifecycle {
  const backoffMs = deps.backoffMs ?? DEFAULT_BACKOFF_MS
  let snapshot: RequestSnapshot = idleRequestSnapshot()
  let currentSessionId: string | null = null
  let runToken = 0
  let settleTerminal: (() => void) | null = null
  let terminalReached: Promise<void> = Promise.resolve()
  const listeners = new Set<(snapshot: RequestSnapshot) => void>()

  function emit(patch: Partial<RequestSnapshot>): void {
    snapshot = { ...snapshot, ...patch }
    for (const listener of [...listeners]) {
      listener(snapshot)
    }
    if (isTerminal(snapshot.state)) {
      settleTerminal?.()
    }
  }

  function beginRun(): number {
    runToken += 1
    terminalReached = new Promise<void>((resolve) => {
      settleTerminal = resolve
    })
    return runToken
  }

  /** True once a newer run has started, so this one must stop mutating state. */
  function isSuperseded(token: number): boolean {
    return token !== runToken
  }

  function subscribe(listener: (snapshot: RequestSnapshot) => void): () => void {
    listeners.add(listener)
    return () => {
      listeners.delete(listener)
    }
  }

  async function pumpStream(
    sessionId: string,
    body: PostMessageBody,
    token: number,
  ): Promise<void> {
    await pumpEvents(sessionId, await deps.post(sessionId, body), token)
  }

  async function pumpEvents(
    sessionId: string,
    stream: AsyncIterable<SseEvent>,
    token: number,
  ): Promise<void> {
    for await (const event of stream) {
      if (isSuperseded(token)) {
        return
      }
      switch (event.event) {
        case 'started':
          emit({
            requestId: event.data.request_id,
            userMessageId: event.data.user_message_id,
            intent: event.data.intent ?? null,
            request: event.data.request ?? null,
          })
          break
        case 'progress':
          emit({ progress: [...snapshot.progress, event.data] })
          break
        case 'delta':
          emit({ text: event.data.text })
          break
        case 'digest':
          emit({ digest: event.data })
          break
        case 'done':
          emit({ state: 'succeeded', terminalStatus: 'succeeded' })
          break
        case 'error':
          emit({
            error: event.data,
            state: event.data.code === 'cancelled' ? 'cancelled' : 'failed',
            terminalStatus: toTerminalStatus(event.data.code ?? '') ?? 'failed',
          })
          break
        default:
          break
      }
    }
    if (!isTerminal(snapshot.state) && !isSuperseded(token)) {
      await reconnect(sessionId, 1, token)
    }
  }

  /** Poll the request with backoff until it reaches a terminal status. */
  async function reconnect(
    sessionId: string,
    startAttempt = 1,
    token: number = runToken,
  ): Promise<void> {
    const requestId = snapshot.requestId
    if (requestId === null) {
      emit({ state: 'failed' })
      return
    }
    // A research run can take about 90 seconds on the server. While it keeps
    // answering `active`, keep polling it for about three minutes in all.
    const patient =
      snapshot.intent === 'research' || snapshot.intent === 'research_followup'
    const maxAttempts = patient ? backoffMs.length + 10 : backoffMs.length
    for (let attempt = startAttempt; attempt <= maxAttempts; attempt += 1) {
      if (isSuperseded(token)) {
        return
      }
      const delay = backoffMs[attempt - 1] ?? backoffMs[backoffMs.length - 1] ?? 0
      emit({ state: 'reconnecting', attempt, nextDelayMs: delay })
      await deps.sleep(delay)
      if (isSuperseded(token)) {
        return
      }
      // A poll that fails is one used attempt, not the end of the recovery: the
      // request is still running on the server, so the next attempt may find it.
      let record: RequestOut | null = null
      try {
        record = await deps.getRequest(sessionId, requestId)
      } catch {
        record = null
      }
      if (isSuperseded(token)) {
        return
      }
      if (record !== null && record.status !== 'active') {
        await settleFromStatus(sessionId, record)
        return
      }
      if (patient && record === null && attempt > backoffMs.length) {
        // A research poll that fails once the normal attempts are spent ends it.
        break
      }
    }
    emit({ state: 'failed', nextDelayMs: null })
  }

  async function settleFromStatus(sessionId: string, record: RequestOut): Promise<void> {
    const status = record.status
    const terminalStatus = toTerminalStatus(status)
    if (status === 'succeeded') {
      emit({ state: 'succeeded', attempt: 0, nextDelayMs: null, terminalStatus })
      await deps.reloadMessages(sessionId)
      return
    }
    if (status === 'cancelled') {
      emit({ state: 'cancelled', attempt: 0, nextDelayMs: null, terminalStatus })
      await deps.reloadMessages(sessionId)
      return
    }
    if (status === 'failed' || status === 'interrupted') {
      emit({
        state: 'failed',
        attempt: 0,
        nextDelayMs: null,
        terminalStatus,
        // The polled record carries the backend's safe copy, which is what the
        // alert shows and what the transcript row it also persisted carries.
        error: {
          code: record.error_code ?? status,
          message: record.error_message ?? '',
        },
      })
      await deps.reloadMessages(sessionId)
    }
  }

  async function send(sessionId: string, body: PostMessageBody): Promise<void> {
    currentSessionId = sessionId
    const token = beginRun()
    emit({ ...idleRequestSnapshot(), sessionId, state: 'streaming' })
    try {
      await pumpStream(sessionId, body, token)
    } catch (error) {
      if (
        error instanceof SseHttpError &&
        error.status === 409 &&
        isBlockedCode(error.code) &&
        !isSuperseded(token)
      ) {
        emit({ ...idleRequestSnapshot(), sessionId, blocked: error.code })
        return
      }
      // A stream that breaks mid-flight is the dropped-stream case: the server keeps
      // running, so poll for the outcome. Without a request id there is nothing to
      // poll, and the send failure belongs to the caller — but the composer must not
      // stay blocked on a request that never started.
      if (!isSuperseded(token) && snapshot.requestId !== null) {
        await reconnect(sessionId, 1, token)
        return
      }
      if (!isSuperseded(token)) {
        emit({ ...idleRequestSnapshot(), sessionId })
      }
      throw error
    }
  }

  /**
   * Continue a pending Juya confirmation as a live run. The digest streams like a
   * send, so progress steps and Cancel work while it runs. A refused continue (for
   * example a stale panel) leaves the lifecycle idle for the caller to reload.
   */
  async function continueJuya(sessionId: string, requestId: string): Promise<void> {
    const open = deps.continueJuya
    if (open === undefined) {
      await resume(sessionId, requestId)
      return
    }
    currentSessionId = sessionId
    const token = beginRun()
    emit({ ...idleRequestSnapshot(), sessionId, requestId, state: 'streaming' })
    try {
      await pumpEvents(sessionId, await open(sessionId, requestId), token)
    } catch (error) {
      if (
        error instanceof SseHttpError &&
        (error.status === 404 || error.status === 409) &&
        !isSuperseded(token)
      ) {
        emit({ ...idleRequestSnapshot() })
        throw error
      }
      if (!isSuperseded(token) && snapshot.requestId !== null) {
        await reconnect(sessionId, 1, token)
        return
      }
      throw error
    }
  }

  async function cancel(): Promise<void> {
    const requestId = snapshot.requestId
    const sessionId = currentSessionId
    if (requestId === null || sessionId === null || isTerminal(snapshot.state)) {
      return
    }
    const status = await deps.cancel(sessionId, requestId)
    if (status === 202) {
      await terminalReached
      return
    }
    const record = await deps.getRequest(sessionId, requestId)
    await settleFromStatus(sessionId, record)
  }

  async function resume(
    sessionId: string,
    requestId: string,
    intent: string | null = null,
  ): Promise<void> {
    currentSessionId = sessionId
    const token = beginRun()
    emit({ ...idleRequestSnapshot(), sessionId, requestId, intent, state: 'reconnecting' })
    await reconnect(sessionId, 1, token)
  }

  return {
    get state() {
      return snapshot
    },
    send,
    continueJuya,
    cancel,
    resume,
    subscribe,
  }
}

/** Production dependencies wired to the generated OpenAPI client. */
export function defaultLifecycleDeps(): LifecycleDeps {
  setupApiClient()
  return {
    post: (sessionId, body) => postMessageStream(sessionId, body),
    continueJuya: (sessionId, requestId) => continueJuyaStream(sessionId, requestId),
    async getRequest(sessionId, requestId): Promise<RequestOut> {
      const result = await getRequestStatusApiV1SessionsSessionIdRequestsRequestIdGet({
        path: { session_id: sessionId, request_id: requestId },
      })
      if (result.data === undefined) {
        throw new Error(
          `request status failed with status ${result.response?.status ?? 0}`,
        )
      }
      return result.data
    },
    async cancel(sessionId, requestId): Promise<number> {
      const result = await cancelRequestApiV1SessionsSessionIdRequestsRequestIdCancelPost({
        path: { session_id: sessionId, request_id: requestId },
      })
      return result.response?.status ?? 0
    },
    async reloadMessages(sessionId: string): Promise<unknown> {
      const result = await listMessagesApiV1SessionsSessionIdMessagesGet({
        path: { session_id: sessionId },
      })
      return result.data
    },
    sleep: (ms: number) =>
      new Promise<void>((resolve) => {
        setTimeout(resolve, ms)
      }),
  }
}
