import type {
  FollowupTarget,
  MessageOut,
  ResolvedRequestOut,
  SessionOut,
} from '@/api/generated/types.gen'
import { t, timeframeLabel, type UiLang } from '@/i18n/labels'
import { sourceKindOf, sourceLabel, toDigestVm, toWarningVm } from '@/vm/digest'
import type { DigestVm, WarningVm } from '@/vm/digest'
import { textOrNull } from '@/vm/entries'
import { toResearchViewVm, type ResearchViewVm } from '@/vm/research'
import type { EntryKind, FollowupActionVm, RefVm } from '@/vm/types'

/** Exact assistant content the backend writes when a request is cancelled. */
export const CANCELLED_ASSISTANT_MESSAGE = 'The request was cancelled.'

/** Exact assistant content the backend writes when the digest workflow fails. */
export const WORKFLOW_FAILED_MESSAGE = 'Digest generation failed.'

/** Exact assistant content the backend writes when the request itself fails. */
export const REQUEST_FAILED_MESSAGE = 'Request failed.'

/** The failure rows the backend persists, which load back as a danger alert. */
const FAILED_ASSISTANT_MESSAGES = [WORKFLOW_FAILED_MESSAGE, REQUEST_FAILED_MESSAGE]

/** What the composer knows about the question it is sending. */
export interface SentSourcesInput {
  names: string[]
  /** The count the run used; null until the resolved request reports one. */
  perSource: number | null
}

/** The chip row under a question: one chip per source, plus the count chip. */
export interface SentSourcesVm {
  sources: { kind: EntryKind; label: string }[]
  perSource: number | null
}

/**
 * The source chips a question carries. Only messages the user sent during this page
 * session have them, and unknown connector names are dropped rather than labelled.
 */
export function toSentSourcesVm(input: SentSourcesInput): SentSourcesVm {
  const sources: SentSourcesVm['sources'] = []
  for (const name of input.names) {
    const kind = sourceKindOf(name)
    if (kind !== null) {
      sources.push({ kind, label: sourceLabel(kind) })
    }
  }
  return { sources, perSource: input.perSource }
}

/** The chips a saved question carries, from what its digest run actually used. */
export function toResolvedSourcesVm(request: ResolvedRequestOut): SentSourcesVm {
  const sources: SentSourcesVm['sources'] = []
  for (const name of request.sources ?? []) {
    const kind = sourceKindOf(name)
    if (kind !== null) {
      sources.push({ kind, label: sourceLabel(kind) })
    }
  }
  return { sources, perSource: request.per_source ?? null }
}

export type MessageKind =
  | 'user'
  | 'digest'
  | 'markdown'
  | 'cancelled'
  | 'failed'
  | 'noresults'
  | 'collectfailed'

/** How a finished digest collect ended, for the no-results and failure blocks. */
export interface CollectionVm {
  outcome: 'no_eligible' | 'failed'
  sources: EntryKind[]
  topic: string | null
  timeframe: string | null
  failedSource: EntryKind | null
  reason: string | null
}

export interface MessageVm {
  id: number
  sequence: number
  kind: MessageKind
  text: string
  createdAt: string
  digest?: DigestVm
  /** The alert a persisted failure carries; set only on a `failed` row. */
  alert?: RequestStateVm
  /** The sources a question was sent with, for messages sent in this page session. */
  chips?: SentSourcesVm
  warnings: WarningVm[]
  /** User message: optional follow-up target chip. */
  ref?: RefVm
  followupAction?: FollowupActionVm
  /** Assistant message: link to the preceding user's follow-up target (`re: #n`). */
  replyRef?: RefVm
  /**
   * Assistant reply to a deep dive: the targeted entry's related display ranks,
   * so the card can offer the same chips its digest row does.
   */
  relatedRanks?: number[]
  /** Set on a finished empty collect or a source failure. */
  collection?: CollectionVm
  /** A stored digest request this row can run again. */
  repeat?: RepeatVm
  /** A Juya request waiting for confirmation before the digest is written. */
  juyaConfirm?: JuyaConfirmVm
  /** A saved research reply: the record its controls act on, and why it stopped. */
  research?: ResearchReplyVm
  /** Assistant message: the structured research reply, when the API sends one. */
  researchView?: ResearchViewVm
  /** What this message asked research to do, on the user row and on its reply. */
  researchRequest?: ResearchRequestVm
  /** Why research did not start, on a reply that reports it. */
  unavailable?: ResearchUnavailableVm
  /** A pending research question with the subjects it offers. */
  clarification?: ResearchClarificationVm
  /** An Ask reply's offer to research the same question for its entry. */
  offer?: ResearchOfferVm
}

/** An Ask reply's offer: the entry, the question, and whether it is still live. */
export interface ResearchOfferVm {
  ref: RefVm
  question: string
  active: boolean
  lang: UiLang
}

/** One pending research question: a variant or a story, and its choices. */
export interface ResearchClarificationVm {
  kind: 'variant' | 'story'
  choices: string[]
  active: boolean
  lang: UiLang
}

export type ResearchUnavailableVm = NonNullable<MessageOut['research_unavailable']>

/** A research message's request, as the thread shows and recovers it. */
export interface ResearchRequestVm {
  kind: 'research' | 'read_more' | 'reanswer' | 'continuation' | 'saved_question'
  /** The entry the request asked about; its title falls back to `#rank`. */
  ref: RefVm
  question: string
  retrieves: boolean
  recordRequestId: string | null
  /** The record request this one continues; null for a first research. */
  continuationOf: string | null
}

/** The controls a saved research reply keeps after the live answer stands down. */
export interface ResearchReplyVm {
  recordRequestId: string
  stopReason: string
  continuationAvailable: boolean
  /** The entry the research asked about; its title falls back to `#rank` as follow-up targets do. */
  ref?: RefVm
}

/** The pending Juya confirmation shown in the thread. */
export interface JuyaConfirmVm {
  storyCount: number
  issue: string
  issueNumber: string
}

/** The stored resolution a Run again or try-source action repeats. */
export interface RepeatVm {
  userMessageId: number
  text: string
  summary: string
  sources: string[]
  perSource: number | null
}

/** Terminal request states the thread shows as an alert rather than a reply. */
export interface RequestStateVm {
  kind: 'failed' | 'interrupted'
  message: string
  canRunAgain: boolean
  /** Offered while the request may still be running, after the polls ran out. */
  canRetryPoll?: boolean
}

const INTERRUPTED_MESSAGE = 'This request was interrupted by a restart'
const FAILED_MESSAGE = 'The request failed.'

export interface RequestStateInput {
  status: string
  error_code?: string | null
  error_message?: string | null
  /** True when the client does not know the outcome yet and can poll again. */
  canRetryPoll?: boolean
}

/**
 * Map a request status to a terminal alert, or null when the status is not one.
 *
 * Only `failed` and `interrupted` produce an alert; `cancelled` is rendered from the
 * cancelled reply message instead.
 */
export function toRequestStateVm(request: RequestStateInput): RequestStateVm | null {
  if (request.status === 'interrupted') {
    return { kind: 'interrupted', message: INTERRUPTED_MESSAGE, canRunAgain: true }
  }
  if (request.status === 'failed') {
    return {
      kind: 'failed',
      message: textOrNull(request.error_message ?? null) ?? FAILED_MESSAGE,
      canRunAgain: true,
      ...(request.canRetryPoll === true ? { canRetryPoll: true } : {}),
    }
  }
  return null
}

/** Session row for the sidebar list. */
export interface SessionVm {
  id: string
  title: string
  isUntitled: boolean
  digestCount: number
  busy: boolean
  updatedAt: string
  timeLabel: string
  groupLabel: string
}

export interface SessionGroupVm {
  label: string
  sessions: SessionVm[]
}

const UNTITLED = 'New conversation'

function parseDate(value: string): Date | null {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

function isSameDay(a: Date, b: Date): boolean {
  return (
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate()
  )
}

/** `20:09` for today, `Sep 21` otherwise, falling back to empty for bad input. */
function timeLabel(date: Date | null, now: Date): string {
  if (date === null) {
    return ''
  }
  if (isSameDay(date, now)) {
    return date.toLocaleTimeString('en-US', {
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
  }
  return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
}

/** `Today`, then a month name, adding the year when it is not the current year. */
function groupLabel(date: Date | null, now: Date): string {
  if (date === null) {
    return ''
  }
  if (isSameDay(date, now)) {
    return 'Today'
  }
  const sameYear = date.getFullYear() === now.getFullYear()
  return date.toLocaleDateString('en-US', {
    month: 'long',
    ...(sameYear ? {} : { year: 'numeric' }),
  })
}

/** Project one session, naming untitled ones and deriving its list labels. */
export function toSessionVm(session: SessionOut, now: Date): SessionVm {
  const title = textOrNull(session.title)
  const parsed = parseDate(session.updated_at)
  return {
    id: session.id,
    title: title ?? UNTITLED,
    isUntitled: title === null,
    digestCount: session.digest_count ?? 0,
    busy: textOrNull(session.active_request_id ?? null) !== null,
    updatedAt: session.updated_at,
    timeLabel: timeLabel(parsed, now),
    groupLabel: groupLabel(parsed, now),
  }
}

/**
 * Group sessions by recency label, preserving the incoming order inside a group.
 *
 * The API returns sessions newest first, so groups appear in first-seen order.
 */
export function groupSessions(sessions: SessionOut[], now: Date): SessionGroupVm[] {
  const groups: SessionGroupVm[] = []
  for (const session of sessions) {
    const vm = toSessionVm(session, now)
    const current = groups.at(-1)
    if (current !== undefined && current.label === vm.groupLabel) {
      current.sessions.push(vm)
      continue
    }
    groups.push({ label: vm.groupLabel, sessions: [vm] })
  }
  return groups
}

/** One saved language, defaulting to English when absent or unknown. */
function uiLang(value: string | null | undefined): UiLang {
  return value === 'zh-CN' ? 'zh-CN' : 'en'
}

/** Map `(digest_id, display_rank)` → entry title from digest messages in the transcript. */
function buildDigestEntryTitleIndex(messages: MessageOut[]): Map<string, string> {
  const index = new Map<string, string>()
  for (const message of messages) {
    if (message.role !== 'assistant' || message.digest === undefined || message.digest === null) {
      continue
    }
    const digestId = message.digest_id
    if (digestId === undefined || digestId === null) {
      continue
    }
    for (const entry of message.digest.entries ?? []) {
      const title = textOrNull(entry.title ?? null)
      const key = `${digestId}:${entry.display_rank}`
      index.set(key, title !== null && title !== '' ? title : `#${entry.display_rank}`)
    }
  }
  return index
}

function followupTargetToRef(
  target: FollowupTarget,
  digestTitles: Map<string, string>,
): RefVm {
  const key = `${target.digest_id}:${target.display_rank}`
  const title = digestTitles.get(key) ?? `#${target.display_rank}`
  return {
    digestId: target.digest_id,
    rank: target.display_rank,
    title,
  }
}

/** Map `(digest_id, display_rank)` → the entry's related ranks, from digest messages. */
function buildDigestRelatedIndex(messages: MessageOut[]): Map<string, number[]> {
  const index = new Map<string, number[]>()
  for (const message of messages) {
    if (message.role !== 'assistant' || message.digest === undefined || message.digest === null) {
      continue
    }
    const digestId = message.digest_id
    if (digestId === undefined || digestId === null) {
      continue
    }
    for (const entry of message.digest.entries ?? []) {
      const related = entry.related_display_ranks
      if (related !== undefined && related.length > 0) {
        index.set(`${digestId}:${entry.display_rank}`, [...related])
      }
    }
  }
  return index
}

export interface MessageMapContext {
  digestTitles: Map<string, string>
  /** Related ranks per `(digest_id, display_rank)`, for a deep-dive reply's chip row. */
  digestRelated?: Map<string, number[]>
  /** The immediately preceding user message's follow-up ref, for assistant `re:`. */
  previousUserRef: RefVm | null
  /** The immediately preceding user message's follow-up action. */
  previousUserAction?: FollowupActionVm | null
  /** The immediately preceding user message's stored resolution, when it has one. */
  previousRequest?: ResolvedRequestOut | null
  /** The immediately preceding user message, for repeat actions. */
  previousUser?: { id: number; text: string; request: ResolvedRequestOut | null } | null
}

const REPEAT_KINDS = new Set<MessageKind>(['digest', 'noresults', 'collectfailed'])

const LANGUAGE_LABELS: Record<UiLang, Record<string, string>> = {
  en: { en: 'English', 'zh-CN': '中文' },
  'zh-CN': { en: '英文', 'zh-CN': '中文' },
}

function formatCountLabel(value: string, lang: UiLang): string {
  if (value === 'all') {
    return t(lang, 'allCount')
  }
  const matched = /^(\d+) of (\d+)$/.exec(value)
  if (matched !== null) {
    return t(lang, 'countOf', { got: matched[1] ?? '', cap: matched[2] ?? '' })
  }
  return value
}

function formatResolvedCount(request: ResolvedRequestOut, lang: UiLang): string | null {
  const counts = request.counts
  if (counts !== undefined && Object.keys(counts).length > 0) {
    const values = Object.values(counts)
    const singleAll =
      values.length === 1 && values[0] === 'all' && (request.sources ?? []).length === 1
    if (singleAll) {
      return t(lang, 'allStories')
    }
    const perSource =
      values.length > 0 &&
      request.per_source !== null &&
      request.per_source !== undefined &&
      values.every((value) => value === String(request.per_source))
    if (perSource) {
      return t(lang, 'perSource', { n: request.per_source ?? '' })
    }
    return values.map((value) => formatCountLabel(value, lang)).join(', ')
  }
  if (request.per_source === null || request.per_source === undefined) {
    return null
  }
  return t(lang, 'perSource', { n: request.per_source })
}

/** The prototype's request summary: sources, count, timeframe, and language. */
export function summarizeRequest(
  request: ResolvedRequestOut,
  lang: UiLang = 'en',
  widened: Record<string, string> = {},
): string {
  const sources = request.sources ?? []
  const sourceLine = sources
    .map((name) => {
      const kind = sourceKindOf(name)
      return kind === null ? name : sourceLabel(kind)
    })
    .filter((label) => label !== '')
    .join(t(lang, 'sourceSeparator'))
  const parts: string[] = []
  const countText = formatResolvedCount(request, lang)
  const counts = request.counts
  if (sources.length === 1 && countText !== null) {
    const name = sourceLine
    if (counts !== undefined && counts[sources[0] ?? ''] === 'all') {
      parts.push(`${name} · ${t(lang, 'allStories')}`)
    } else if (
      counts !== undefined &&
      Object.keys(counts).length === 1 &&
      sources[0] !== undefined
    ) {
      const label = counts[sources[0]]
      parts.push(
        label !== undefined ? `${name} · ${formatCountLabel(label, lang)}` : name,
      )
    } else {
      parts.push(`${name} · ${countText}`)
    }
  } else if (sourceLine !== '') {
    parts.push(sourceLine)
    if (countText !== null) {
      parts.push(countText)
    }
  } else if (countText !== null) {
    parts.push(countText)
  }
  const timeframe = textOrNull(request.timeframe ?? null)
  const widenedSources = sources.filter((name) => widened[name] !== undefined)
  if (timeframe !== null && widenedSources.length > 0) {
    // Run again replays the requested window; show what the run actually used too.
    const windowText = (name: string): string => {
      const requested = timeframeLabel(timeframe, lang)
      const effective = widened[name]
      return effective === undefined
        ? requested
        : `${requested} → ${timeframeLabel(effective, lang)}`
    }
    if (widenedSources.length === sources.length) {
      parts.push(windowText(sources[0] ?? ''))
    } else {
      for (const name of sources) {
        const kind = sourceKindOf(name)
        const label = kind === null ? name : sourceLabel(kind)
        parts.push(`${label}${t(lang, 'windowPrefix')}${windowText(name)}`)
      }
    }
  } else if (timeframe !== null) {
    parts.push(timeframeLabel(timeframe, lang))
  } else {
    const windows = request.windows ?? {}
    const resolved = sources
      .map((name) => ({ name, window: textOrNull(windows[name] ?? null) }))
      .filter((entry): entry is { name: string; window: string } => entry.window !== null)
    const uniform =
      resolved.length > 0 &&
      resolved.length === sources.length &&
      resolved.every((entry) => entry.window === resolved[0]?.window)
    if (uniform && resolved[0] !== undefined) {
      parts.push(timeframeLabel(resolved[0].window, lang))
    } else {
      for (const entry of resolved) {
        const kind = sourceKindOf(entry.name)
        const label = kind === null ? entry.name : sourceLabel(kind)
        parts.push(`${label}${t(lang, 'windowPrefix')}${timeframeLabel(entry.window, lang)}`)
      }
    }
  }
  const language = textOrNull(request.language ?? null)
  if (language !== null) {
    parts.push(LANGUAGE_LABELS[lang][language] ?? language)
  }
  return parts.join(' · ')
}

/** Effective window per source from saved `window_widened` warnings; bad detail is ignored. */
function widenedWindows(warnings: MessageOut['warnings']): Record<string, string> {
  const out: Record<string, string> = {}
  for (const warning of warnings ?? []) {
    if (warning.code !== 'window_widened' || typeof warning.detail !== 'string') {
      continue
    }
    try {
      const parsed: unknown = JSON.parse(warning.detail)
      const effective =
        typeof parsed === 'object' && parsed !== null
          ? (parsed as Record<string, unknown>).effective_timeframe
          : undefined
      if (typeof effective === 'string' && effective !== '') {
        out[warning.connector] = effective
      }
    } catch {
      // Malformed detail: keep the plain summary.
    }
  }
  return out
}

function attachRepeat(
  vm: MessageVm,
  context: MessageMapContext | undefined,
  warnings: MessageOut['warnings'] = [],
): void {
  const user = context?.previousUser
  if (
    user === undefined ||
    user === null ||
    user.request === null ||
    user.id <= 0 ||
    !REPEAT_KINDS.has(vm.kind)
  ) {
    return
  }
  vm.repeat = {
    userMessageId: user.id,
    text: user.text,
    summary: summarizeRequest(user.request, vm.digest?.lang ?? 'en', widenedWindows(warnings)),
    sources: [...(user.request.sources ?? [])],
    perSource: user.request.per_source ?? null,
  }
}

/** Codes the backend treats as a whole-source abort, copied from collection_outcomes.py. */
const SOURCE_FAILURE_CODES = new Set([
  'juya_rss_unavailable',
  'search_failed',
  'invalid_search_response',
  'no_input',
  'request_failed',
  'rate_limited',
  'auth_missing',
  'anti_bot_blocked',
  'proxy_connection_failed',
  'auth_required_missing',
  'auth_required_rejected',
])

function collectionFrom(
  outcome: 'no_eligible' | 'failed',
  request: ResolvedRequestOut | null | undefined,
  failure?: { source: EntryKind | null; reason: string | null },
): CollectionVm {
  const sources: EntryKind[] = []
  for (const name of request?.sources ?? []) {
    const kind = sourceKindOf(name)
    if (kind !== null) {
      sources.push(kind)
    }
  }
  const topics = (request?.topics ?? []).map((topic) => topic.trim()).filter((topic) => topic !== '')
  return {
    outcome,
    sources,
    topic: topics.length > 0 ? topics.join(', ') : null,
    timeframe: textOrNull(request?.timeframe ?? null),
    failedSource: failure?.source ?? null,
    reason: failure?.reason ?? null,
  }
}

function sourceFailure(
  warnings: MessageOut['warnings'],
): { source: EntryKind | null; reason: string | null } {
  const warning = (warnings ?? []).find((item) => SOURCE_FAILURE_CODES.has(item.code))
  if (warning === undefined) {
    return { source: null, reason: null }
  }
  return {
    source: sourceKindOf(warning.connector),
    reason: textOrNull(warning.message),
  }
}

/**
 * Classify one transcript message. Prefer `toMessages` for full transcripts so entry
 * titles and assistant `re:` links resolve from digest rows.
 */
export function toMessageVm(message: MessageOut, context?: MessageMapContext): MessageVm {
  const warnings = message.warnings ?? []
  const titles = context?.digestTitles ?? new Map<string, string>()
  const vm: MessageVm = {
    id: message.id,
    sequence: message.sequence,
    kind: 'markdown',
    text: message.content,
    createdAt: message.created_at,
    warnings: warnings.map((warning) => toWarningVm(warning)),
    research: researchReply(message, titles),
  }
  if (message.research_request) {
    vm.researchRequest = researchRequestVm(message.research_request, titles)
    if (message.role === 'user') {
      vm.text = researchUserText(vm.researchRequest, message.content)
      vm.ref = vm.researchRequest.ref
    }
  }
  if (message.research_unavailable) {
    vm.unavailable = message.research_unavailable
  }
  if (message.role !== 'user' && message.research_view) {
    const request = vm.researchRequest
    vm.researchView = toResearchViewVm(message.research_view, {
      lang: request?.ref.lang ?? 'en',
      ref: request?.ref ?? null,
      retrieves: request?.retrieves ?? true,
      requestKind: request?.kind ?? null,
      continuesMessageId: message.research_request?.continues_message_id ?? null,
    })
  }
  if (message.role === 'user') {
    vm.kind = 'user'
    if (message.request) {
      vm.chips = toResolvedSourcesVm(message.request)
    }
    if (message.juya_confirmation !== undefined && message.juya_confirmation !== null) {
      vm.juyaConfirm = {
        storyCount: message.juya_confirmation.story_count,
        issue: message.juya_confirmation.issue,
        issueNumber: message.juya_confirmation.issue_number,
      }
    }
    if (message.followup_target !== undefined && message.followup_target !== null) {
      vm.ref = followupTargetToRef(message.followup_target, titles)
      const action = message.followup_action
      if (action === 'deep_dive' || action === 'ask') {
        vm.followupAction = action
      }
    }
    return vm
  }
  if (
    message.digest !== null &&
    message.digest !== undefined &&
    message.collection_outcome === 'no_eligible'
  ) {
    vm.kind = 'noresults'
    vm.collection = collectionFrom('no_eligible', context?.previousRequest)
    attachRepeat(vm, context)
    return vm
  }
  if (
    message.digest !== null &&
    message.digest !== undefined &&
    message.collection_outcome === 'failed'
  ) {
    vm.kind = 'collectfailed'
    vm.collection = collectionFrom(
      'failed',
      context?.previousRequest,
      sourceFailure(message.warnings),
    )
    attachRepeat(vm, context)
    return vm
  }
  if (message.digest !== null && message.digest !== undefined) {
    vm.kind = 'digest'
    vm.digest = toDigestVm({
      digest: message.digest,
      digestId: message.digest_id ?? null,
      warnings,
      // The question's own resolution, not the session preference: a source named in
      // the message (or dropped from it) is what this run actually asked for.
      connectorNames: context?.previousRequest?.sources ?? null,
    })
    vm.warnings = vm.digest.warnings
    if (context?.previousUserRef !== undefined && context?.previousUserRef !== null) {
      vm.replyRef = context.previousUserRef
    }
    attachRepeat(vm, context, warnings)
    return vm
  }
  if (message.content === CANCELLED_ASSISTANT_MESSAGE) {
    vm.kind = 'cancelled'
    return vm
  }
  if (FAILED_ASSISTANT_MESSAGES.includes(message.content.trim())) {
    vm.kind = 'failed'
    vm.alert = { kind: 'failed', message: vm.text, canRunAgain: true }
    return vm
  }
  if (vm.researchRequest !== undefined) {
    // A research reply names its own entry, so the link survives a question on an older page.
    vm.replyRef = vm.researchRequest.ref
  } else if (context?.previousUserRef !== undefined && context?.previousUserRef !== null) {
    vm.replyRef = context.previousUserRef
  }
  const clarification = message.research_clarification
  if (
    message.role !== 'user' &&
    clarification !== undefined &&
    clarification !== null &&
    clarification.kind !== 'entry' &&
    (clarification.choices ?? []).length > 0
  ) {
    // Only a subject question becomes buttons; an entry clarification keeps its text.
    vm.clarification = {
      kind: clarification.kind,
      choices: [...(clarification.choices ?? [])],
      active: clarification.active,
      lang: uiLang(clarification.language),
    }
  }
  const offer = message.research_offer
  if (message.role !== 'user' && offer !== undefined && offer !== null) {
    vm.offer = {
      ref: researchRef(offer.target, offer.language, titles),
      question: offer.question,
      active: offer.active,
      lang: uiLang(offer.language),
    }
  }
  attachDeepDiveRelated(vm, context, message.followup_related_display_ranks)
  return vm
}

/**
 * A deep-dive reply is markdown, so it has no entry of its own. Give it the
 * targeted entry's related ranks, which the digest row it came from shows. The API
 * carries them on the message, so they survive the digest being on an older page;
 * the loaded digest rows stay as the fallback.
 */
function researchReply(
  message: MessageOut,
  titles: Map<string, string>,
): ResearchReplyVm | undefined {
  const research = message.research
  if (message.role !== 'assistant' || research == null) {
    return undefined
  }
  const reply: ResearchReplyVm = {
    recordRequestId: research.record_request_id,
    stopReason: research.stop_reason,
    continuationAvailable: research.continuation_available,
  }
  const target = message.research_request?.target
  if (target !== undefined && target !== null) {
    reply.ref = researchRef(target, message.research_request?.language, titles)
  }
  return reply
}

/**
 * What a research user row says: the saved question alone, the action's label for
 * a read-more or re-answer, and what was typed otherwise.
 */
function researchUserText(request: ResearchRequestVm, content: string): string {
  const lang = request.ref.lang ?? 'en'
  if (request.kind === 'saved_question') {
    return request.question
  }
  if (request.kind === 'read_more') {
    return t(lang, 'readMoreAction')
  }
  if (request.kind === 'reanswer') {
    return t(lang, 'reanswerAction')
  }
  return content
}

function researchRef(
  target: FollowupTarget,
  language: string | null | undefined,
  titles: Map<string, string>,
): RefVm {
  return {
    ...followupTargetToRef(target, titles),
    ...(language === 'en' || language === 'zh-CN' ? { lang: language as UiLang } : {}),
  }
}

function researchRequestVm(
  request: NonNullable<MessageOut['research_request']>,
  titles: Map<string, string>,
): ResearchRequestVm {
  return {
    kind: request.kind,
    ref: researchRef(request.target, request.language, titles),
    question: request.question,
    retrieves: request.retrieves,
    recordRequestId: request.record_request_id ?? null,
    continuationOf: request.continuation_of ?? null,
  }
}

function attachDeepDiveRelated(
  vm: MessageVm,
  context: MessageMapContext | undefined,
  carried: number[] | undefined,
): void {
  const ref = vm.replyRef
  if (ref === undefined || context?.previousUserAction !== 'deep_dive') {
    return
  }
  if (carried !== undefined && carried.length > 0) {
    vm.relatedRanks = [...carried]
    return
  }
  const related = context.digestRelated?.get(`${ref.digestId}:${ref.rank}`)
  if (related !== undefined && related.length > 0) {
    vm.relatedRanks = [...related]
  }
}

/** Sort and map a page of API messages; resolves follow-up titles from digest rows. */
export function toMessages(loaded: MessageOut[]): MessageVm[] {
  const sorted = [...loaded].sort((a, b) => a.sequence - b.sequence)
  const digestTitles = buildDigestEntryTitleIndex(sorted)
  const digestRelated = buildDigestRelatedIndex(sorted)
  let previousUserRef: RefVm | null = null
  let previousUserAction: FollowupActionVm | null = null
  let previousRequest: ResolvedRequestOut | null = null
  let previousUser: MessageMapContext['previousUser'] = null
  const out: MessageVm[] = []
  for (const message of sorted) {
    const vm = toMessageVm(message, {
      digestTitles,
      digestRelated,
      previousUserRef,
      previousUserAction,
      previousRequest,
      previousUser,
    })
    out.push(vm)
    if (message.role === 'user') {
      previousUserRef = vm.ref ?? null
      previousUserAction = vm.followupAction ?? null
      previousRequest = message.request ?? null
      previousUser = {
        id: message.id,
        text: message.content,
        request: message.request ?? null,
      }
    }
  }
  return out
}
