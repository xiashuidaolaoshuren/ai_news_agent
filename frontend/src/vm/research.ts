/**
 * View-model for one structured research reply. API types stop here: components
 * bind to these shapes only, and passage ids never leave this module.
 */
import type {
  ResearchFindingOut,
  ResearchRequestOut,
  ResearchSourceOut,
  ResearchViewOut,
} from '@/api/generated/types.gen'
import { t, type LabelKey, type UiLang } from '@/i18n/labels'
import type { RefVm } from '@/vm/types'

/** How one source ended, from the API's completeness and outcome. */
export type ResearchStatus =
  | 'read'
  | 'part'
  | 'unsupported'
  | 'inaccessible'
  | 'refused'
  | 'failed'

/** What the source is to the entry, plus the seeded excerpt that has none. */
export type ResearchRelationship =
  | 'original_source'
  | 'original_developer'
  | 'variant_maintainer'
  | 'saved_excerpt'

/** One source row: where it is, what happened to it, and when it was read. */
export interface ResearchSourceVm {
  number: number
  url: string
  /** Host and path, split so the tail stays whole and the head takes the ellipsis. */
  hostPath: { head: string; tail: string }
  status: ResearchStatus
  /** False for a source that was never read, so it is neither linked nor evidence. */
  read: boolean
  /** True only for a source that was read over http or https. */
  linkable: boolean
  relationship: ResearchRelationship | null
  /** ISO time the source was read or snapshotted; null when it was never read. */
  readAt: string | null
  /** True when `readAt` is a saved digest snapshot rather than a retrieval. */
  snapshot: boolean
  /** True when the run reused saved evidence instead of fetching the source. */
  reused: boolean
}

/** The last characters of a URL stay whole, as in the prototype's source rows. */
const TAIL_LENGTH = 18

/**
 * Host plus path, split in two so a narrow row truncates in the middle. A URL
 * that cannot be parsed is shown as it was given.
 */
export function hostPath(url: string): { head: string; tail: string } {
  let text: string
  try {
    const parsed = new URL(url)
    text = `${parsed.host}${parsed.pathname}`.replace(/\/$/, '')
  } catch {
    return { head: url, tail: '' }
  }
  const cut = Math.max(0, text.length - TAIL_LENGTH)
  return { head: text.slice(0, cut), tail: text.slice(cut) }
}

function isHttpUrl(url: string): boolean {
  try {
    const protocol = new URL(url).protocol
    return protocol === 'http:' || protocol === 'https:'
  } catch {
    return false
  }
}

function statusOf(source: ResearchSourceOut): ResearchStatus {
  if (source.completeness === 'complete') {
    return 'read'
  }
  if (source.completeness === 'truncated') {
    return 'part'
  }
  if (source.completeness === 'unsupported') {
    return 'unsupported'
  }
  if (source.outcome === 'inaccessible') {
    return 'inaccessible'
  }
  if (source.outcome === 'refused') {
    return 'refused'
  }
  return 'failed'
}

function relationshipOf(source: ResearchSourceOut): ResearchRelationship | null {
  if (source.relationship === 'original_source') {
    return 'original_source'
  }
  if (source.relationship === 'original_developer') {
    return 'original_developer'
  }
  if (source.relationship === 'variant_maintainer') {
    return 'variant_maintainer'
  }
  // A seeded digest excerpt has no relationship of its own, only a snapshot time.
  if (source.relationship == null && source.snapshot_at != null) {
    return 'saved_excerpt'
  }
  return null
}

/** What a time on a source row or a saved reply is: a read, a reuse, or a snapshot. */
export type ReadTimeKind = 'read' | 'saved' | 'snapshot' | 'evidence'

const TIME_LABEL_KEYS: Record<ReadTimeKind, LabelKey> = {
  read: 'researchReadTime',
  saved: 'researchSavedTime',
  snapshot: 'researchSnapshotTime',
  evidence: 'researchEvidenceTime',
}

function twoDigits(value: number): string {
  return String(value).padStart(2, '0')
}

/** `today 20:04`, `Sep 21, 08:00`, or `Sep 21, 2025, 08:00`, in local time. */
function whenLabel(date: Date, now: Date, lang: UiLang): string {
  const time = `${twoDigits(date.getHours())}:${twoDigits(date.getMinutes())}`
  if (isSameDay(date, now)) {
    return lang === 'zh-CN' ? `今天 ${time}` : `today ${time}`
  }
  const sameYear = date.getFullYear() === now.getFullYear()
  if (lang === 'zh-CN') {
    const day = `${date.getMonth() + 1} 月 ${date.getDate()} 日`
    return sameYear ? `${day} ${time}` : `${date.getFullYear()} 年 ${day} ${time}`
  }
  const day = date.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(sameYear ? {} : { year: 'numeric' }),
  })
  return `${day}, ${time}`
}

function isSameDay(a: Date, b: Date): boolean {
  return (
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate()
  )
}

/**
 * One source row's read time, or a saved reply's evidence time. Empty when the
 * time cannot be parsed, so the row simply shows none.
 */
export function readTimeLabel(
  iso: string,
  now: Date,
  lang: UiLang,
  kind: ReadTimeKind = 'read',
): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) {
    return ''
  }
  return t(lang, TIME_LABEL_KEYS[kind], { when: whenLabel(date, now, lang) })
}

/** What the count line tallies, in the order the prototype lists them. */
type SourceTally = 'read' | 'part' | 'unsupported' | 'saved' | 'not'

const TALLY_KEYS: Record<SourceTally, LabelKey> = {
  read: 'researchNRead',
  part: 'researchNPart',
  unsupported: 'researchNUnsup',
  saved: 'researchNSaved',
  not: 'researchNNot',
}

const TALLY_ORDER: SourceTally[] = ['read', 'part', 'unsupported', 'saved', 'not']

function tallyOf(source: ResearchSourceVm): SourceTally {
  if (!source.read) {
    return source.status === 'unsupported' ? 'unsupported' : 'not'
  }
  if (source.reused) {
    return 'saved'
  }
  return source.status === 'part' ? 'part' : 'read'
}

/** `2 read · 1 read in part · 2 not read`, leaving out what did not happen. */
export function sourceCountLine(sources: ResearchSourceVm[], lang: UiLang): string {
  const counts = new Map<SourceTally, number>()
  for (const source of sources) {
    const tally = tallyOf(source)
    counts.set(tally, (counts.get(tally) ?? 0) + 1)
  }
  return TALLY_ORDER.filter((tally) => counts.has(tally))
    .map((tally) => `${counts.get(tally) ?? 0} ${t(lang, TALLY_KEYS[tally])}`)
    .join(' · ')
}

/** Why a run stopped, by the API's reason; null for a normal stop. */
const STOP_KEYS: Record<string, LabelKey> = {
  retrieval_limit: 'researchStopReads',
  deadline: 'researchStopTime',
  model_call_limit: 'researchStopCalls',
  token_limit: 'researchStopTokens',
  payload_limit: 'researchStopFit',
  invalid_decision: 'researchStopStep',
  final_failure: 'researchStopFinal',
  final_output_limit: 'researchStopOutputLimit',
  no_progress: 'researchStopRepeat',
}

export function stopLine(reason: string, lang: UiLang): string | null {
  const key = STOP_KEYS[reason]
  return key === undefined ? null : t(lang, key)
}

/** One source row of a research reply. Its passages are resolved per citation. */
export function toResearchSourceVm(source: ResearchSourceOut): ResearchSourceVm {
  const read = source.read
  const snapshot = source.retrieved_at == null && source.snapshot_at != null
  return {
    number: source.number,
    url: source.url,
    hostPath: hostPath(source.url),
    status: statusOf(source),
    read,
    linkable: read && isHttpUrl(source.url),
    relationship: relationshipOf(source),
    readAt: read ? (source.retrieved_at ?? source.snapshot_at ?? null) : null,
    snapshot,
    reused: source.reused,
  }
}

/** One `[n]` button: the passages a finding cites from that source. */
export interface ResearchCitationVm {
  number: number
  /** The cited passage texts, in citation order, without their ids. */
  passages: string[]
}

/** One finding of a research reply. */
export interface ResearchFindingVm {
  /** Stable key inside the reply, so a citation can name the finding it belongs to. */
  key: string
  claim: string
  assumptions: string[]
  citations: ResearchCitationVm[]
}

/** What the reply's own request says about it, which the view alone does not carry. */
export interface ResearchViewInput {
  lang: UiLang
  ref: RefVm | null
  retrieves: boolean
  requestKind: ResearchRequestOut['kind'] | null
  continuesMessageId: number | null
}

/** One structured research or saved-evidence reply, as the thread renders it. */
export interface ResearchViewVm {
  lang: UiLang
  ref: RefVm | null
  recordRequestId: string
  /** True when the reply answers from saved evidence and nothing was fetched. */
  saved: boolean
  /** True when the reply answers a question about an earlier research record. */
  ask: boolean
  /** The reply this one continues; null when it starts the research or asks about a record. */
  continuesMessageId: number | null
  continuationAvailable: boolean
  /** The answer's summary; null when the run produced no answer. */
  summary: string | null
  /** What the sources were, for a reply with no answer; null otherwise. */
  applicationSummary: string | null
  documented: ResearchFindingVm[]
  estimates: ResearchFindingVm[]
  qualifications: string[]
  unresolvedGap: string | null
  limitations: string[]
  sources: ResearchSourceVm[]
  sourceCountLine: string
  stopLine: string | null
  evidenceAt: string | null
}

/** One run of text: plain, a backticked span shown as code, or a `**bold**` span shown as strong. */
export interface TextSegment {
  text: string
  kind: 'text' | 'code' | 'strong'
}

/** A backticked span (taken raw) or a `**bold**` span; whichever starts first wins. */
const EMPHASIS_SPAN = /`([^`]+)`|\*\*([^*\n]+)\*\*/g

/**
 * Split text at backticked and bold spans, so a claim or passage can show `code`
 * and **strong** without any of it being parsed as HTML. An unmatched or empty
 * pair, and single `*` or `_`, stay plain text.
 */
export function textSegments(text: string): TextSegment[] {
  const segments: TextSegment[] = []
  let last = 0
  let match: RegExpExecArray | null
  EMPHASIS_SPAN.lastIndex = 0
  while ((match = EMPHASIS_SPAN.exec(text)) !== null) {
    if (match.index > last) {
      segments.push({ text: text.slice(last, match.index), kind: 'text' })
    }
    if (match[1] !== undefined) {
      segments.push({ text: match[1], kind: 'code' })
    } else {
      segments.push({ text: match[2] ?? '', kind: 'strong' })
    }
    last = match.index + match[0].length
  }
  if (last < text.length) {
    segments.push({ text: text.slice(last), kind: 'text' })
  }
  return segments
}

/** Paragraphs of a passage: split at blank lines, trimmed, empty ones dropped. */
export function textParagraphs(text: string): string[] {
  return text
    .split(/\n\s*\n/)
    .map((paragraph) => paragraph.trim())
    .filter((paragraph) => paragraph !== '')
}

/** A finding's `[n]` buttons: one per distinct source, each with that source's cited passages. */
function citationsOf(
  finding: ResearchFindingOut,
  passages: Map<string, string>,
): ResearchCitationVm[] {
  const byNumber = new Map<number, { ids: Set<string>; passages: string[] }>()
  for (const citation of finding.citations ?? []) {
    const text = passages.get(`${citation.source_number}:${citation.passage_id}`)
    if (text === undefined) {
      continue
    }
    let entry = byNumber.get(citation.source_number)
    if (entry === undefined) {
      entry = { ids: new Set(), passages: [] }
      byNumber.set(citation.source_number, entry)
    }
    if (!entry.ids.has(citation.passage_id)) {
      entry.ids.add(citation.passage_id)
      entry.passages.push(text)
    }
  }
  return [...byNumber].map(([number, entry]) => ({ number, passages: entry.passages }))
}

function findingsOf(
  findings: ResearchFindingOut[] | undefined,
  prefix: 'doc' | 'est',
  passages: Map<string, string>,
): ResearchFindingVm[] {
  return (findings ?? []).map((finding, index) => ({
    key: `${prefix}${index}`,
    claim: finding.claim,
    assumptions: [...(finding.assumptions ?? [])],
    citations: citationsOf(finding, passages),
  }))
}

/** Map one `research_view` and what its request asked into the thread's reply model. */
export function toResearchViewVm(view: ResearchViewOut, input: ResearchViewInput): ResearchViewVm {
  const sources = (view.sources ?? []).map(toResearchSourceVm)
  const passages = new Map<string, string>()
  for (const source of view.sources ?? []) {
    for (const passage of source.passages ?? []) {
      passages.set(`${source.number}:${passage.passage_id}`, passage.text)
    }
  }
  const countLine = sourceCountLine(sources, input.lang)
  const summary = view.summary ?? null
  return {
    lang: input.lang,
    ref: input.ref,
    recordRequestId: view.record_request_id,
    saved: view.kind === 'saved' || !input.retrieves,
    ask: input.requestKind === 'saved_question',
    continuesMessageId: input.continuesMessageId,
    continuationAvailable: view.continuation_available,
    summary,
    applicationSummary:
      summary !== null
        ? null
        : countLine === ''
          ? t(input.lang, 'researchNoAnswerNone')
          : t(input.lang, 'researchNoAnswer', { counts: countLine }),
    documented: findingsOf(view.documented, 'doc', passages),
    estimates: findingsOf(view.estimates, 'est', passages),
    qualifications: [...(view.qualifications ?? [])],
    unresolvedGap: view.unresolved_gap ?? null,
    limitations: [...(view.limitations ?? [])],
    sources,
    sourceCountLine: countLine,
    stopLine: stopLine(view.stop_reason, input.lang),
    evidenceAt: view.evidence_at ?? null,
  }
}

const STATUS_KEYS: Record<ResearchStatus, LabelKey> = {
  read: 'researchStRead',
  part: 'researchStPart',
  unsupported: 'researchStUnsup',
  inaccessible: 'researchStNoopen',
  refused: 'researchStRefused',
  failed: 'researchStFailed',
}

const RELATIONSHIP_KEYS: Record<ResearchRelationship, LabelKey> = {
  original_source: 'researchRelOrig',
  original_developer: 'researchRelDev',
  variant_maintainer: 'researchRelMaint',
  saved_excerpt: 'researchRelExcerpt',
}

/** How one source row's status reads. */
export function sourceStatusLabel(status: ResearchStatus, lang: UiLang): string {
  return t(lang, STATUS_KEYS[status])
}

/** What one source is to the entry, or nothing when it is not known. */
export function sourceRelationshipLabel(
  relationship: ResearchRelationship | null,
  lang: UiLang,
): string {
  return relationship === null ? '' : t(lang, RELATIONSHIP_KEYS[relationship])
}

/** The kind of time one row's read time is: a snapshot, a reuse, or a fresh read. */
export function readTimeKindOf(source: ResearchSourceVm): ReadTimeKind {
  if (source.snapshot) {
    return 'snapshot'
  }
  return source.reused ? 'saved' : 'read'
}
