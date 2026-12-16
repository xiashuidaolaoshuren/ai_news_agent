/**
 * Visual-compare entry. Renders the prototype fixtures through the production
 * components so the thread, digest reply, and hover card can be compared against
 * the approved OpenDesign prototype. Not part of the app build.
 */
import { createApp, h, ref } from 'vue'

import '@/style.css'

import Composer from '@/components/composer/Composer.vue'
import HistoryPanel from '@/components/history/HistoryPanel.vue'
import SettingsDialog from '@/components/settings/SettingsDialog.vue'
import Thread from '@/components/thread/Thread.vue'

import type {
  HistorySearchMatchOut,
  HistorySearchResultOut,
} from '@/api/generated/types.gen'
import type { HistoryPanelVm } from '@/vm'
import { toHistoryMatchVm, toHistoryPanelVm } from '@/vm'
import type { DigestVm, EntryVm, JuyaIssueVm, MessageVm, SectionVm } from '@/vm'
import type { KeysVm, SourceProfileVm } from '@/vm/settings'
import { HF_FIXTURES, HIST_FIXTURES, JUYA_FIXTURES, GH_FIXTURES } from '@/vm/fixtures/prototype'
import { toVmFromFixture } from '@/vm/fixtures/toVmFromFixture'
import { toRequestStateVm, type RequestStateVm } from '@/vm/session'
import {
  toCancelledVm,
  toRunVm,
  type CancelledVm,
  type RunVm,
  type RunVmInput,
} from '@/vm/run'
import {
  parseSources,
  toComposerVm,
  validateComposer,
  type ComposerVm,
  type ComposerVmInput,
} from '@/vm/composer'

const juya = JUYA_FIXTURES.map(toVmFromFixture)
const hf = HF_FIXTURES.map(toVmFromFixture)
const github = GH_FIXTURES.map(toVmFromFixture)

/** The prototype's saved digest entries, as the history search returns them. */
const historiaMatches: HistorySearchMatchOut[] = HIST_FIXTURES.map((entry, index) => ({
  ref: {
    token: `d15r${entry.rank}`,
    digest_id: 15,
    run_id: 4,
    entry_id: index + 1,
    rank: entry.rank,
  },
  generated_at: `${entry.source ?? '2026-10-01'}T20:04:00`,
  source_kind: entry.kind,
  title: entry.title,
  url: entry.url,
  excerpt: entry.summary ?? null,
  score: 1,
  topics: entry.topic === undefined ? [] : [entry.topic],
}))

// Fixture assets are served beside this page. The hover card only accepts http(s)
// urls, as the API data does, so resolve them against the dev server here.
for (const entry of github) {
  entry.previewUrl = entry.previewUrl === null ? null : new URL(entry.previewUrl, window.location.href).href
}

function range(entries: EntryVm[]): [number, number] {
  return [entries[0]?.rank ?? 0, entries[entries.length - 1]?.rank ?? 0]
}

function section(kind: SectionVm['kind'], label: string, subtitle: string, entries: EntryVm[]): SectionVm {
  const [rangeStart, rangeEnd] = range(entries)
  return { kind, label, lang: entries[0]?.lang ?? 'en', subtitle, count: entries.length, rangeStart, rangeEnd, entries }
}

const juyaIssue: JuyaIssueVm = {
  issueId: '2026-10-01',
  eyebrow: 'AI 早报 · 2026-10-01',
  coverUrl: '/demo/previews/juya-cover-20261001.png',
  coverAlt: 'Google 发布 Gemini 4 Argon',
  leadTitle: 'Google 发布 Gemini 4 Argon',
  issueUrl: 'https://daily.juya.uk',
  stories: juya,
}

const juyaSection = section('juya', 'Juya', '橘鸦 AI 早报', juya)
juyaSection.juyaIssues = [juyaIssue]

const digest: DigestVm = {
  ref: 'd15',
  digestId: 15,
  generatedAt: '2026-10-01T20:04:00',
  lang: 'en',
  itemCount: juya.length + hf.length + github.length,
  sourcesReturned: 3,
  sourcesTotal: 4,
  warnings: [
    {
      source: 'bilibili',
      label: 'Bilibili',
      code: 'timeout',
      message:
        'Request timed out. 0 of 5 items returned; other sources completed normally.',
    },
  ],
  sections: [
    juyaSection,
    section('huggingface', 'Hugging Face', 'Trending models', hf),
    section('github', 'GitHub', 'Trending repositories', github),
  ],
}

const messages: MessageVm[] = [
  {
    id: 1,
    sequence: 1,
    kind: 'user',
    text: 'What shipped in AI models and agent tooling this week? Focus on what I should actually learn from.',
    createdAt: '2026-10-01T20:04:00',
    warnings: [],
  },
  {
    id: 2,
    sequence: 2,
    kind: 'digest',
    text: '',
    createdAt: '2026-10-01T20:04:00',
    digest,
    warnings: digest.warnings,
  },
  {
    id: 3,
    sequence: 3,
    kind: 'user',
    text: 'What is a GGUF quant, and should I care?',
    createdAt: '2026-10-01T20:09:00',
    warnings: [],
  },
  {
    id: 4,
    sequence: 4,
    kind: 'markdown',
    text: [
      '### What a GGUF quant is',
      '',
      'A GGUF file is a **quantized** copy of a model, packed for `llama.cpp` and friends.',
      '',
      '- Lower precision, smaller file',
      '- Runs on CPU or a small GPU',
      '',
      '> Check the base model line in the comparison table before you download.',
    ].join('\n'),
    createdAt: '2026-10-01T20:09:00',
    warnings: [],
  },
]

/**
 * Prototype review toolbar. Review-only, so it lives here rather than in `src/`.
 *
 * Every state the spec's thread table lists now has a production component; the
 * composer states (busy, validation) and the history panel arrive with T8-T9.
 */
type PrototypeView = {
  id: string
  label: string
  implemented: boolean
}

const PROTOTYPE_VIEWS: PrototypeView[] = [
  { id: 'digest', label: 'Digest reply', implemented: true },
  { id: 'empty', label: 'Empty conversation', implemented: true },
  { id: 'loading', label: 'Loading conversation', implemented: true },
  { id: 'loadfailed', label: 'Load failed', implemented: true },
  { id: 'streaming', label: 'Streaming', implemented: true },
  { id: 'writing', label: 'Writing digest', implemented: true },
  { id: 'streamtext', label: 'Streaming text', implemented: true },
  { id: 'busy', label: 'Conversation busy', implemented: true },
  { id: 'cancelled', label: 'Cancelled', implemented: true },
  { id: 'cancelledtext', label: 'Cancelled reply', implemented: true },
  { id: 'failed', label: 'Failed', implemented: true },
  { id: 'interrupted', label: 'Interrupted', implemented: true },
  { id: 'reconnecting', label: 'Reconnecting', implemented: true },
  { id: 'reconnected', label: 'Reconnected', implemented: true },
  { id: 'history', label: 'History results', implemented: true },
  { id: 'historyopen', label: 'History opened result', implemented: true },
  { id: 'historymd', label: 'History markdown fallback', implemented: true },
  { id: 'historyloading', label: 'History opened loading', implemented: true },
  { id: 'nomatch', label: 'No history matches', implemented: true },
  { id: 'historyerror', label: 'History failed search', implemented: true },
  { id: 'validation', label: 'Validation error', implemented: true },
  { id: 'juya-confirm', label: 'Juya confirmation', implemented: true },
  { id: 'settings', label: 'Settings sources', implemented: true },
  { id: 'settingsauth', label: 'Settings GitHub auth', implemented: true },
  { id: 'settingsfocus', label: 'Settings gear jump', implemented: true },
]

/** The views that show the history panel beside the thread. */
const HISTORY_VIEWS = new Set([
  'history',
  'historyopen',
  'historymd',
  'historyloading',
  'nomatch',
  'historyerror',
])

/** A search response over the prototype's saved digest entries. */
function historyResult(overrides: Partial<HistorySearchResultOut> = {}): HistorySearchResultOut {
  return {
    matches: historiaMatches,
    scanned_count: 42,
    archive_truncated: false,
    caveats: [],
    ...overrides,
  }
}

/** Panel state for one review view, built through the production mapper. */
function historyVmFor(view: string): HistoryPanelVm {
  const filters = { text: 'qwen', source: 'all', topic: '', from: '', to: '' }
  const catalog = [
    { name: 'juya', label: 'Juya' },
    { name: 'huggingface', label: 'Hugging Face' },
    { name: 'openrouter', label: 'OpenRouter' },
    { name: 'github', label: 'GitHub' },
    { name: 'zhihu', label: 'Zhihu' },
  ]
  const markdown = [
    'Rank 1 · Qwen',
    '### Family card · Qwen3.8-Flash-Next',
    '#### Hub stats\n\n| Trending | 30-day downloads |\n| --- | --- |\n| 3,955 | 4,810 |',
    '#### Reading these numbers\n\n- Hub trending reflects popularity, not model quality or fitness for your use case.',
    '#### Source\n\n- [hf.co](https://huggingface.co/Qwen/Qwen3.8-Flash-Next) · model page for `Qwen/Qwen3.8-Flash-Next`',
  ].join('\n\n')
  const firstMatch = historiaMatches[0]
  function openedFor(entry: EntryVm | null, status: 'loading' | 'ready'): HistoryPanelVm {
    return toHistoryPanelVm({
      filters,
      status: 'ready',
      result: historyResult(),
      error: null,
      opened:
        firstMatch === undefined
          ? null
          : {
              match: toHistoryMatchVm(firstMatch),
              status,
              item: status === 'loading' ? null : { token: firstMatch.ref.token, entry, markdown },
              error: null,
            },
      catalog,
    })
  }
  switch (view) {
    case 'historyopen':
      return openedFor(hf[0] ?? null, 'ready')
    case 'historymd':
      return openedFor(null, 'ready')
    case 'historyloading':
      return openedFor(null, 'loading')
    case 'nomatch':
      return toHistoryPanelVm({
        filters,
        status: 'ready',
        result: historyResult({ matches: [] }),
        error: null,
        opened: null,
        catalog,
      })
    case 'historyerror':
      return toHistoryPanelVm({
        filters,
        status: 'error',
        result: null,
        error: "Unknown source 'typo'; allowed: github, juya, zhihu",
        opened: null,
        catalog,
      })
    default:
      return toHistoryPanelVm({
        filters,
        status: 'ready',
        result: historyResult({ archive_truncated: true }),
        error: null,
        opened: null,
        catalog,
      })
  }
}

/** The prototype's run state: two sources done, one running, one still queued. */
const RUN_SOURCES = ['juya', 'huggingface', 'github', 'bilibili']

function runInput(overrides: Partial<RunVmInput> = {}): RunVmInput {
  return {
    state: 'streaming',
    progress: [
      {
        stage: 'Done juya: Found 5 juya results.',
        source: 'juya',
        status: 'done',
        count: 5,
        at: '20:14:03',
      },
      {
        stage: 'Done huggingface: Found 5 huggingface results.',
        source: 'huggingface',
        status: 'done',
        count: 5,
        at: '20:14:05',
      },
      { stage: 'Calling github…', source: 'github', status: 'running', count: null, at: null },
    ],
    text: '',
    attempt: 0,
    nextDelayMs: null,
    selectedSources: RUN_SOURCES,
    startedAt: '20:14:01',
    droppedAt: null,
    endedAt: null,
    reconnected: false,
    reconnectLeaving: false,
    holding: false,
    ...overrides,
  }
}

/** Every source finished, so the card shows the writing phase and the shimmer lines. */
const FINISHED_PROGRESS: RunVmInput['progress'] = [
  {
    stage: 'Done juya: Found 5 juya results.',
    source: 'juya',
    status: 'done',
    count: 5,
    at: '20:14:03',
  },
  {
    stage: 'Done huggingface: Found 5 huggingface results.',
    source: 'huggingface',
    status: 'done',
    count: 5,
    at: '20:14:05',
  },
  {
    stage: 'Done github: Found 5 github results.',
    source: 'github',
    status: 'done',
    count: 5,
    at: '20:14:07',
  },
  {
    stage: 'Tool failed bilibili: collection failed.',
    source: 'bilibili',
    status: 'failed',
    count: null,
    at: '20:14:09',
  },
]

const askMessage: MessageVm = {
  id: 5,
  sequence: 5,
  kind: 'user',
  text: 'Any new speech-recognition models I could run locally?',
  createdAt: '2026-10-01T20:14:00',
  warnings: [],
}

const FOLLOWUP_TEXT = [
  '### What a GGUF quant is',
  '',
  'A GGUF file is a **quantized** copy of a model, packed for `llama.cpp` and friends.',
  '',
  '- Lower precision, smaller file',
  '- Runs on CPU or a small GPU',
].join('\n')

interface ViewState {
  messages: MessageVm[]
  run: RunVm | null
  cancelled: CancelledVm | null
  alert: RequestStateVm | null
  loading?: boolean
  loadError?: string | null
}

const NO_STATE: ViewState = { messages: [], run: null, cancelled: null, alert: null }

function stateFor(view: string): ViewState {
  switch (view) {
    case 'empty':
      return NO_STATE
    case 'loading':
      return { ...NO_STATE, loading: true }
    case 'loadfailed':
      return { ...NO_STATE, loadError: 'backend down' }
    case 'streaming':
      return { ...NO_STATE, messages: [askMessage], run: toRunVm(runInput()) }
    case 'writing':
      return {
        ...NO_STATE,
        messages: [askMessage],
        run: toRunVm(runInput({ progress: FINISHED_PROGRESS })),
      }
    case 'streamtext':
      return {
        ...NO_STATE,
        messages: [askMessage],
        run: toRunVm(runInput({ progress: [], text: FOLLOWUP_TEXT })),
      }
    case 'reconnecting':
      return {
        ...NO_STATE,
        messages: [askMessage],
        run: toRunVm(
          runInput({ state: 'reconnecting', attempt: 2, nextDelayMs: 6000, droppedAt: '20:14:09' }),
        ),
      }
    case 'reconnected':
      return {
        ...NO_STATE,
        messages: [askMessage],
        run: toRunVm(
          runInput({
            state: 'succeeded',
            reconnected: true,
            droppedAt: '20:14:09',
            progress: FINISHED_PROGRESS,
          }),
        ),
      }
    case 'cancelled':
      return {
        ...NO_STATE,
        messages: [askMessage],
        cancelled: toCancelledVm(runInput({ state: 'cancelled', endedAt: '20:14:07' })),
      }
    case 'cancelledtext':
      return {
        ...NO_STATE,
        messages: [askMessage],
        cancelled: toCancelledVm(
          runInput({ state: 'cancelled', endedAt: '20:14:30', progress: [], text: FOLLOWUP_TEXT }),
        ),
      }
    case 'failed':
      return {
        ...NO_STATE,
        messages: [askMessage],
        alert: toRequestStateVm({
          status: 'failed',
          error_code: 'workflow_error',
          error_message: 'Something went wrong.',
        }),
      }
    case 'interrupted':
      return {
        ...NO_STATE,
        messages: [askMessage],
        alert: toRequestStateVm({ status: 'interrupted', error_code: null, error_message: null }),
      }
    case 'juya-confirm':
      return {
        ...NO_STATE,
        messages: [
          {
            ...askMessage,
            juyaConfirm: { storyCount: 25, issue: '2026-06-16', issueNumber: 'juya-rss-1' },
          },
        ],
      }
    default:
      return { ...NO_STATE, messages }
  }
}

/** The prototype's own review toolbar state, mapped onto a composer view-model. */
const CATALOG = parseSources({
  defaults: ['juya'],
  sources: [
    { name: 'juya', default: true },
    { name: 'huggingface', default: false },
    { name: 'github', default: false },
    { name: 'zhihu', default: false },
    { name: 'bilibili', default: false },
  ],
})

/** The prototype's default selection: Juya, Hugging Face, GitHub, Bilibili. */
const DEFAULT_SELECTED = ['juya', 'huggingface', 'github', 'bilibili']

const BUSY_TEXT = 'Also include Zhihu discussions about these models'
const VALIDATION_TEXT = 'Compare the new speech-recognition models'

function composerVmFor(view: string): ComposerVm {
  const base: ComposerVmInput = {
    text: '',
    sources: CATALOG,
    selected: DEFAULT_SELECTED,
    errors: {},
    busy: false,
    notice: 'none',
    countsSeen: true,
    ref: null,
  }
  switch (view) {
    case 'streaming':
    case 'writing':
    case 'streamtext':
      return toComposerVm({ ...base, busy: true, notice: 'running' })
    case 'reconnecting':
    case 'reconnected':
      return toComposerVm({ ...base, busy: true, notice: 'reconnecting' })
    case 'busy':
      return toComposerVm({ ...base, text: BUSY_TEXT, busy: true, notice: 'blocked' })
    case 'validation':
      return toComposerVm({
        ...base,
        text: VALIDATION_TEXT,
        selected: [],
        errors: validateComposer({ text: VALIDATION_TEXT, selected: [] }),
      })
    default:
      return toComposerVm(base)
  }
}

const KEYS_DRAFT = {
  llmKey: '',
  llmUrl: '',
  llmModel: '',
  github: '',
  hf: '',
  zhihu: '',
  bilibiliSessdata: '',
  bilibiliBiliJct: '',
  bilibiliBuvid3: '',
}

/** The Keys panel in its prototype states: normal, read-only, unreadable. */
function keysVmFor(view: string): KeysVm {
  const readOnly = view === 'keysro'
  const bad = view === 'keysbad'
  return {
    readOnly,
    llmUnreadable: bad,
    llmConfig: bad
      ? {
          state: 'unreadable',
          model: { value: null, source: 'unavailable' },
          baseUrl: { value: null, source: 'unavailable' },
        }
      : {
          state: 'active',
          model: { value: 'gpt-4o-mini', source: 'environment' },
          baseUrl: { value: 'OpenAI SDK default endpoint', source: 'default' },
        },
    draft: { ...KEYS_DRAFT },
    rows: {
      OPENAI_API_KEY: bad
        ? { status: 'bad', last4: null, version: 'v2' }
        : { status: 'app', last4: 'a1b2', version: 'v1' },
      OPENAI_BASE_URL: { status: 'env', last4: null, version: 'v1' },
      OPENAI_MODEL: { status: 'none', last4: null, version: null },
      GITHUB_TOKEN: { status: 'env', last4: '9f3c', version: 'v1' },
      HUGGINGFACE_TOKEN: { status: 'none', last4: null, version: null },
      ZHIHU_ACCESS_SECRET: { status: 'app', last4: '4d2e', version: 'v1' },
      BILIBILI_SESSDATA: { status: 'none', last4: null, version: null },
      BILIBILI_BILI_JCT: { status: 'none', last4: null, version: null },
      BILIBILI_BUVID3: { status: 'none', last4: null, version: null },
    },
    messages: {},
    results: {},
    testing: null,
    githubAuthError: true,
  }
}

/** The prototype's source profile values, in host field names. */
const SOURCE_PROFILES: SourceProfileVm[] = [
  { name: 'juya', hidden: false, itemCount: 5 },
  {
    name: 'github',
    hidden: false,
    itemCount: 5,
    keywords: ['agent', 'mcp'],
    minStars: 50,
    language: 'TypeScript',
  },
  { name: 'huggingface', hidden: false, itemCount: 5, pipelineTag: 'text-generation' },
  { name: 'openrouter', hidden: false, itemCount: 5, freeOnly: true },
  { name: 'zhihu', hidden: false, itemCount: 5 },
  { name: 'bilibili', hidden: true },
]

/** `?state=empty` still opens the empty conversation, as it did before the toolbar. */
function initialView(): string {
  const state = new URLSearchParams(window.location.search).get('state')
  if (state !== null && PROTOTYPE_VIEWS.some((view) => view.id === state)) {
    return state
  }
  return 'digest'
}

function PrototypeStateBar(onSelect: (id: string) => void, active: string) {
  return h(
    'div',
    {
      class: 'proto',
      role: 'toolbar',
      'aria-label': 'Prototype states (review only, not part of the product)',
      'data-od-id': 'prototype-state-bar',
    },
    [
      h('span', { class: 'proto-label' }, 'Prototype · state'),
      ...PROTOTYPE_VIEWS.map((view) =>
        h(
          'button',
          {
            type: 'button',
            'data-view': view.id,
            'aria-pressed': String(active === view.id),
            disabled: !view.implemented,
            title: view.implemented ? undefined : 'Added with T7/T8/T9',
            onClick: () => {
              if (view.implemented) {
                onSelect(view.id)
              }
            },
          },
          view.label,
        ),
      ),
    ],
  )
}

createApp({
  setup() {
    const view = ref(initialView())
    return () => {
      if (view.value.startsWith('keys') || view.value.startsWith('settings')) {
        const onSources = view.value.startsWith('settings')
        return h(SettingsDialog, {
          vm: {
            open: true,
            tab: onSources ? 'sources' : 'keys',
            language: 'source_default',
            profiles: onSources ? SOURCE_PROFILES : [],
            fieldErrors: {},
            saved: false,
            loadError: null,
            focus: view.value === 'settingsfocus' ? 'github' : null,
            keys: {
              ...keysVmFor('keys'),
              githubAuthError: view.value === 'settingsauth',
            },
          },
          onFocusDone: () => undefined,
        })
      }
      return h('div', { class: 'compare' }, [
        PrototypeStateBar((next) => {
          view.value = next
        }, view.value),
        h('div', { class: 'stage' }, [
          h('div', { class: 'stage-main' }, [
            h(Thread, {
              ...stateFor(view.value),
              catalog: CATALOG.map((source) => ({
                name: source.name,
                label: source.label,
                kind: source.kind,
              })),
            }),
            h(Composer, { vm: composerVmFor(view.value) }),
          ]),
          ...(HISTORY_VIEWS.has(view.value)
            ? [
                h('aside', { class: 'panel' }, [
                  h(HistoryPanel, {
                    vm: historyVmFor(view.value),
                    onOpen: () => {
                      view.value = 'historyopen'
                    },
                    onCloseResult: () => {
                      view.value = 'history'
                    },
                    onRetry: () => {
                      view.value = 'history'
                    },
                    onClear: () => {
                      view.value = 'history'
                    },
                  }),
                ]),
              ]
            : []),
        ]),
      ])
    }
  },
}).mount('#app')