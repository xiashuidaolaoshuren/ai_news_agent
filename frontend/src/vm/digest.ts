import type { ConnectorWarning, DigestView, JuyaDigestEntryView, SourceKind } from '@/api/generated/types.gen'
import type { ApiDigestEntry } from '@/vm/entries'
import { resolveDemoAsset, safeHttpUrl, textOrNull, toEntryVm } from '@/vm/entries'
import { digestLang, entryLang, t, type UiLang } from '@/i18n/labels'
import type { EntryKind, EntryVm } from '@/vm/types'

export type SectionSubtitle = string | null

/** One Juya issue with its stories, collapsed into a single cover block. */
export interface JuyaIssueVm {
  issueId: string
  eyebrow: string
  coverUrl: string | null
  coverAlt: string | null
  leadTitle: string | null
  issueUrl: string | null
  stories: EntryVm[]
}

export interface SectionVm {
  kind: EntryKind
  label: string
  /** Language of the section's chrome: its first entry's language. */
  lang: UiLang
  subtitle: SectionSubtitle
  count: number
  rangeStart: number
  rangeEnd: number
  entries: EntryVm[]
  juyaIssues?: JuyaIssueVm[]
}

const SOURCE_LABELS: Record<EntryKind, string> = {
  juya: 'Juya',
  huggingface: 'Hugging Face',
  github: 'GitHub',
  zhihu: 'Zhihu',
  bilibili: 'Bilibili',
  openrouter: 'OpenRouter',
}

/** Section subtitle in the section's language; the Juya subtitle is its name. */
function sectionSubtitle(kind: EntryKind, lang: UiLang): string | null {
  switch (kind) {
    case 'juya':
      return '橘鸦 AI 早报'
    case 'huggingface':
      return t(lang, 'trendingModels')
    case 'github':
      return t(lang, 'trendingRepos')
    case 'openrouter':
      return t(lang, 'modelsYouCanCall')
    default:
      return null
  }
}

/** Display label for a source kind. */
export function sourceLabel(kind: SourceKind): string {
  return SOURCE_LABELS[kind]
}

/** Entry kind for a connector name, or null when the name is not a known source. */
export function sourceKindOf(name: string): EntryKind | null {
  return name in SOURCE_LABELS ? (name as EntryKind) : null
}

function juyaEyebrow(date: string | null | undefined): string {
  const day = textOrNull(date ?? null)
  return day === null ? 'AI 早报' : `AI 早报 · ${day}`
}

/**
 * Group a Juya section's entries by `issue.id`.
 *
 * The cover comes from the first entry in the group that has one. Entries without
 * an issue id share a single coverless group. No issue number is ever produced.
 */
export function toJuyaIssuesVm(
  apis: JuyaDigestEntryView[],
  vms: EntryVm[],
): JuyaIssueVm[] {
  const groups = new Map<string, JuyaIssueVm>()
  apis.forEach((api, index) => {
    const vm = vms[index]
    if (vm === undefined) {
      return
    }
    const issueId = textOrNull(api.issue?.id ?? null) ?? ''
    let group = groups.get(issueId)
    if (group === undefined) {
      group = {
        issueId,
        eyebrow: juyaEyebrow(api.issue?.date),
        coverUrl: resolveDemoAsset(api.issue?.cover_url),
        coverAlt: textOrNull(api.issue?.lead_title ?? null),
        leadTitle: textOrNull(api.issue?.lead_title ?? null),
        issueUrl: safeHttpUrl(api.issue?.url),
        stories: [],
      }
      groups.set(issueId, group)
    } else if (group.coverUrl === null) {
      group.coverUrl = resolveDemoAsset(api.issue?.cover_url)
    }
    group.stories.push(vm)
  })
  return [...groups.values()]
}

/**
 * Group entries into contiguous `source_kind` runs, preserving entry order.
 *
 * Interleaved kinds produce several sections of the same kind; the rank range is
 * the first and last `display_rank` in the run, so ranges stay continuous.
 */
export function toSectionsVm(entries: ApiDigestEntry[]): SectionVm[] {
  const sections: SectionVm[] = []
  const sectionApis: ApiDigestEntry[][] = []
  for (const api of entries) {
    const vm: EntryVm = toEntryVm(api)
    const current = sections.at(-1)
    if (current !== undefined && current.kind === vm.kind) {
      current.entries.push(vm)
      current.count += 1
      current.rangeEnd = vm.rank
      sectionApis.at(-1)?.push(api)
      continue
    }
    sections.push({
      kind: vm.kind,
      label: SOURCE_LABELS[vm.kind],
      lang: vm.lang,
      subtitle: sectionSubtitle(vm.kind, vm.lang),
      count: 1,
      rangeStart: vm.rank,
      rangeEnd: vm.rank,
      entries: [vm],
    })
    sectionApis.push([api])
  }
  sections.forEach((section, index) => {
    if (section.kind !== 'juya') {
      return
    }
    const apis = (sectionApis[index] ?? []).filter(
      (api): api is JuyaDigestEntryView => api.source_kind === 'juya',
    )
    section.juyaIssues = toJuyaIssuesVm(apis, section.entries)
  })
  return sections
}

/** Connector warning ready for an `alert-warn` block. */
export interface WarningVm {
  source: string
  label: string
  code: string
  message: string
}

/** When a scheduled digest was due and when it was actually collected. */
export interface DigestScheduleVm {
  scheduledFor: string
  collectedAt: string | null
  /** The schedule's IANA zone, which both times are shown in. Absent when unknown. */
  timezone?: string
}

export interface DigestVm {
  /** Set only on a digest that came from a scheduled run. */
  schedule?: DigestScheduleVm
  /** Chinese only when every entry is Chinese. */
  lang: UiLang
  ref: string | null
  /** Numeric id for follow-up targets and data-ref attributes. */
  digestId: number | null
  generatedAt: string
  itemCount: number
  sourcesReturned: number
  sourcesTotal: number
  warnings: WarningVm[]
  sections: SectionVm[]
}

export interface DigestVmInput {
  digest: DigestView
  digestId?: number | null
  warnings?: ConnectorWarning[]
  connectorNames?: string[] | null
}

/**
 * Connector warning with a display label; unknown connectors keep their raw name.
 * The OpenRouter window notice is localized here; other warning text stays as the API sent it.
 */
export function toWarningVm(warning: ConnectorWarning, lang: UiLang = 'en'): WarningVm {
  const known = (SOURCE_LABELS as Record<string, string | undefined>)[warning.connector]
  const isWindowNotice = warning.connector === 'openrouter' && warning.code === 'window_widened'
  return {
    source: warning.connector,
    label: known ?? warning.connector,
    code: warning.code,
    message: isWindowNotice ? t(lang, 'windowNotice') : warning.message,
  }
}

function sourceNames(warning: ConnectorWarning): EntryKind | null {
  return warning.connector in SOURCE_LABELS ? (warning.connector as EntryKind) : null
}

/**
 * Warnings for requested sources that neither returned an entry nor warned.
 *
 * A connector that collects cleanly with nothing in the window says nothing at all,
 * so the reply would otherwise count it as returned. Synthesized here rather than in
 * the backend so a quiet source never reads as a broken one in credential health.
 */
function noItemsWarnings(
  connectorNames: readonly string[],
  warned: ReadonlySet<EntryKind>,
  returned: ReadonlySet<EntryKind>,
  lang: UiLang,
): WarningVm[] {
  const out: WarningVm[] = []
  for (const name of connectorNames) {
    if (!(name in SOURCE_LABELS)) {
      continue
    }
    const kind = name as EntryKind
    if (returned.has(kind) || warned.has(kind)) {
      continue
    }
    out.push({
      source: kind,
      label: SOURCE_LABELS[kind],
      code: 'no_items',
      message: t(lang, 'noItems'),
    })
  }
  return out
}

/** Project a digest and its connector warnings onto the digest-reply view-model. */
/** The schedule zone of a scheduled digest, or nothing when the server gave none. */
function scheduleZone(zone: string | null | undefined): { timezone?: string } {
  const value = textOrNull(zone ?? null)
  return value === null ? {} : { timezone: value }
}

export function toDigestVm(input: DigestVmInput): DigestVm {
  const entries = (input.digest.entries ?? []) as ApiDigestEntry[]
  const sections = toSectionsVm(entries)
  const seen = new Set<EntryKind>()
  for (const kind of input.connectorNames ?? []) {
    if (kind in SOURCE_LABELS) {
      seen.add(kind as EntryKind)
    }
  }
  for (const section of sections) {
    seen.add(section.kind)
  }
  for (const warning of input.warnings ?? []) {
    const kind = sourceNames(warning)
    if (kind !== null) {
      seen.add(kind)
    }
  }
  const returned = new Set<EntryKind>(sections.map((section) => section.kind))
  const warned = new Set<EntryKind>(
    (input.warnings ?? []).map(sourceNames).filter((kind) => kind !== null),
  )
  const lang = digestLang(
    entries.map((entry) => entryLang(entry.output_language, String(entry.source_kind ?? ''))),
  )
  const warnings = [
    ...(input.warnings ?? []).map((warning) => toWarningVm(warning, lang)),
    ...noItemsWarnings(input.connectorNames ?? [], warned, returned, lang),
  ]
  const scheduledFor = textOrNull(input.digest.scheduled_for ?? null)
  return {
    ...(scheduledFor === null
      ? {}
      : {
          schedule: {
            scheduledFor,
            collectedAt: textOrNull(input.digest.collected_at ?? null),
            ...scheduleZone(input.digest.schedule_timezone),
          },
        }),
    lang,
    ref: typeof input.digestId === 'number' ? `d${input.digestId}` : null,
    digestId: typeof input.digestId === 'number' ? input.digestId : null,
    generatedAt: input.digest.generated_at,
    itemCount: entries.length,
    sourcesReturned: returned.size,
    sourcesTotal: seen.size,
    warnings,
    sections,
  }
}
