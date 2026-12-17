import { describe, expect, it } from 'vitest'

import type { ResearchSourceOut, ResearchViewOut } from '@/api/generated/types.gen'
import {
  hostPath,
  readTimeLabel,
  sourceCountLine,
  stopLine,
  textParagraphs,
  textSegments,
  toResearchSourceVm,
  toResearchViewVm,
  type ResearchViewInput,
} from '@/vm/research'

function source(overrides: Partial<ResearchSourceOut> = {}): ResearchSourceOut {
  return {
    number: 1,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B',
    read: true,
    outcome: 'retrieved',
    completeness: 'complete',
    relationship: 'original_source',
    publisher: null,
    retrieved_at: '2026-10-01T20:04:00Z',
    snapshot_at: null,
    reused: false,
    passages: [{ passage_id: 'e1:p1', text: 'CLM-v0.1-8B is an 8.2B-parameter reranker.' }],
    ...overrides,
  }
}

describe('toResearchSourceVm', () => {
  it('maps a fully read source to a linkable row with its relationship and read time', () => {
    expect(toResearchSourceVm(source())).toEqual({
      number: 1,
      url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B',
      hostPath: { head: 'huggingface.co/Contrast', tail: 'ive-LM/CLM-v0.1-8B' },
      status: 'read',
      read: true,
      linkable: true,
      relationship: 'original_source',
      readAt: '2026-10-01T20:04:00Z',
      snapshot: false,
      reused: false,
    })
  })

  it('maps completeness and outcome to one status each', () => {
    expect(toResearchSourceVm(source({ completeness: 'truncated' })).status).toBe('part')
    expect(toResearchSourceVm(source({ completeness: 'unsupported', read: false })).status).toBe(
      'unsupported',
    )
    expect(
      toResearchSourceVm(
        source({ read: false, outcome: 'inaccessible', completeness: 'unsuccessful' }),
      ).status,
    ).toBe('inaccessible')
    expect(
      toResearchSourceVm(source({ read: false, outcome: 'refused', completeness: 'unsuccessful' }))
        .status,
    ).toBe('refused')
    expect(
      toResearchSourceVm(source({ read: false, outcome: 'failed', completeness: 'unsuccessful' }))
        .status,
    ).toBe('failed')
  })

  it('links only a source that was read over http or https', () => {
    const unread = toResearchSourceVm(
      source({ read: false, outcome: 'refused', completeness: 'unsuccessful', retrieved_at: null }),
    )
    expect(unread.linkable).toBe(false)
    expect(unread.read).toBe(false)
    expect(unread.readAt).toBeNull()

    const local = toResearchSourceVm(source({ url: 'file:///C:/docs/model-card.md' }))
    expect(local.linkable).toBe(false)
    expect(local.read).toBe(true)
    expect(local.hostPath).toEqual({ head: '/C:/', tail: 'docs/model-card.md' })

    expect(toResearchSourceVm(source({ url: 'http://example.com/a' })).linkable).toBe(true)
  })

  it('keeps the other relationships and marks a reused source', () => {
    expect(toResearchSourceVm(source({ relationship: 'original_developer' })).relationship).toBe(
      'original_developer',
    )
    expect(toResearchSourceVm(source({ relationship: 'variant_maintainer' })).relationship).toBe(
      'variant_maintainer',
    )
    expect(toResearchSourceVm(source({ reused: true })).reused).toBe(true)
  })

  it('reads a seeded digest excerpt as saved, with its snapshot time', () => {
    const excerpt = toResearchSourceVm(
      source({
        relationship: null,
        completeness: 'truncated',
        retrieved_at: null,
        snapshot_at: '2026-09-21T08:00:00Z',
        reused: true,
      }),
    )
    expect(excerpt.relationship).toBe('saved_excerpt')
    expect(excerpt.readAt).toBe('2026-09-21T08:00:00Z')
    expect(excerpt.snapshot).toBe(true)

    const unknown = toResearchSourceVm(source({ relationship: null, retrieved_at: null }))
    expect(unknown.relationship).toBeNull()
    expect(unknown.readAt).toBeNull()
    expect(unknown.snapshot).toBe(false)
  })
})

describe('hostPath', () => {
  it('keeps the last 18 characters whole and drops a trailing slash', () => {
    expect(hostPath('https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/')).toEqual({
      head: 'huggingface.co/Contrast',
      tail: 'ive-LM/CLM-v0.1-8B',
    })
    expect(hostPath('https://example.com/a')).toEqual({ head: '', tail: 'example.com/a' })
  })

  it('shows a URL it cannot parse as it was given', () => {
    expect(hostPath('not a url')).toEqual({ head: 'not a url', tail: '' })
  })
})

describe('readTimeLabel', () => {
  const NOW = new Date(2026, 9, 1, 21, 0)
  const iso = (year: number, month: number, day: number, hour: number, minute: number): string =>
    new Date(year, month, day, hour, minute).toISOString()

  it('says today for a read on the same day', () => {
    expect(readTimeLabel(iso(2026, 9, 1, 20, 4), NOW, 'en')).toBe('Read today 20:04')
    expect(readTimeLabel(iso(2026, 9, 1, 20, 4), NOW, 'zh-CN')).toBe('今天 20:04 读取')
  })

  it('adds the day for an older read, and the year for one in another year', () => {
    expect(readTimeLabel(iso(2026, 8, 21, 8, 0), NOW, 'en')).toBe('Read Sep 21, 08:00')
    expect(readTimeLabel(iso(2025, 11, 25, 9, 5), NOW, 'en')).toBe('Read Dec 25, 2025, 09:05')
    expect(readTimeLabel(iso(2025, 11, 25, 9, 5), NOW, 'zh-CN')).toBe('2025 年 12 月 25 日 09:05 读取')
  })

  it('marks reused evidence as not freshly checked', () => {
    expect(readTimeLabel(iso(2026, 8, 21, 8, 0), NOW, 'en', 'saved')).toBe(
      'Saved earlier · read Sep 21, 08:00 · not freshly checked',
    )
    expect(readTimeLabel(iso(2026, 8, 21, 8, 0), NOW, 'zh-CN', 'saved')).toBe(
      '此前保存 · 9 月 21 日 08:00 读取 · 未重新核对',
    )
  })

  it('names a digest snapshot as a snapshot', () => {
    expect(readTimeLabel(iso(2026, 8, 21, 8, 0), NOW, 'en', 'snapshot')).toBe(
      'Saved earlier · snapshot Sep 21, 08:00 · not freshly checked',
    )
  })

  it('labels the evidence time of a saved reply', () => {
    expect(readTimeLabel(iso(2026, 9, 1, 20, 4), NOW, 'en', 'evidence')).toBe(
      'Evidence read today 20:04',
    )
    expect(readTimeLabel(iso(2026, 9, 1, 20, 4), NOW, 'zh-CN', 'evidence')).toBe(
      '证据读取于 今天 20:04',
    )
  })

  it('returns nothing for a time it cannot parse', () => {
    expect(readTimeLabel('not a time', NOW, 'en')).toBe('')
  })
})

describe('sourceCountLine', () => {
  it('counts read, read in part, unsupported, saved earlier and not read, in that order', () => {
    const sources = [
      source({ number: 1 }),
      source({ number: 2 }),
      source({ number: 3, completeness: 'truncated' }),
      source({ number: 4, completeness: 'unsupported', read: false }),
      source({ number: 5, reused: true }),
      source({ number: 6, read: false, outcome: 'refused', completeness: 'unsuccessful' }),
      source({ number: 7, read: false, outcome: 'failed', completeness: 'unsuccessful' }),
    ].map(toResearchSourceVm)

    expect(sourceCountLine(sources, 'en')).toBe(
      '2 read · 1 read in part · 1 unsupported format · 1 saved earlier · 2 not read',
    )
    expect(sourceCountLine(sources, 'zh-CN')).toBe(
      '2 个已读取 · 1 个部分读取 · 1 个格式不支持 · 1 个此前保存 · 2 个未读取',
    )
  })

  it('leaves out what did not happen, and is empty without sources', () => {
    const sources = [
      source({ number: 1 }),
      source({ number: 2, read: false, outcome: 'inaccessible', completeness: 'unsuccessful' }),
    ].map(toResearchSourceVm)

    expect(sourceCountLine(sources, 'en')).toBe('1 read · 1 not read')
    expect(sourceCountLine([], 'en')).toBe('')
  })
})

describe('stopLine', () => {
  it('explains each reason a run stopped early', () => {
    expect(stopLine('retrieval_limit', 'en')).toBe('Stopped at the limit of 6 reads.')
    expect(stopLine('deadline', 'en')).toBe('Stopped at the time budget of about 90 seconds.')
    expect(stopLine('model_call_limit', 'en')).toBe(
      'Stopped at the limit on model calls for one run.',
    )
    expect(stopLine('token_limit', 'en')).toBe('Stopped at the token budget for one run.')
    expect(stopLine('payload_limit', 'en')).toBe(
      'Stopped because the evidence did not fit in one answer.',
    )
    expect(stopLine('invalid_decision', 'en')).toBe(
      'Stopped because one model step was not usable.',
    )
    expect(stopLine('final_failure', 'en')).toBe('The final answer could not be produced.')
    expect(stopLine('final_output_limit', 'en')).toBe(
      'The answer was too long for one reply. Ask about a smaller part using the saved evidence.',
    )
    expect(stopLine('no_progress', 'en')).toBe(
      'Stopped because repeated reads added nothing new.',
    )
    expect(stopLine('retrieval_limit', 'zh-CN')).toBe('已达到 6 次读取的上限，研究停止。')
    expect(stopLine('final_output_limit', 'zh-CN')).toBe(
      '回答过长，无法放在一条回复中。请使用已保存的证据询问其中较小的一部分。',
    )
    expect(stopLine('no_progress', 'zh-CN')).toBe('重复读取没有带来新信息，研究停止。')
  })

  it('says nothing for a normal stop or a reason it does not know', () => {
    expect(stopLine('model_stop', 'en')).toBeNull()
    expect(stopLine('something_new', 'en')).toBeNull()
  })
})

const SOURCES: ResearchSourceOut[] = [
  source({
    number: 1,
    passages: [
      { passage_id: 'e1:p1', text: 'CLM-v0.1-8B is an 8.2B-parameter reranker.' },
      { passage_id: 'e1:p2', text: 'The model can be loaded in 4-bit with bitsandbytes.' },
      { passage_id: 'e1:p3', text: 'A passage no finding cites.' },
    ],
  }),
  source({
    number: 2,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/resolve/main/config.json',
    relationship: 'variant_maintainer',
    passages: [{ passage_id: 'e2:p1', text: '"max_position_embeddings": 40960' }],
  }),
  source({
    number: 3,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/blob/main/README.md',
    relationship: 'variant_maintainer',
    passages: [{ passage_id: 'e3:p1', text: 'Load with device_map="auto".' }],
  }),
  source({
    number: 4,
    url: 'https://huggingface.co/Qwen/Qwen3-8B',
    relationship: 'original_developer',
    completeness: 'truncated',
    passages: [{ passage_id: 'e4:p1', text: 'Qwen3-8B, number of parameters: 8.2B.' }],
  }),
  source({ number: 5, url: 'https://blog.example.com/rerankers-on-8gb', read: false, outcome: 'refused', completeness: 'unsuccessful', relationship: null, retrieved_at: null }),
  source({ number: 6, url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/discussions', read: false, outcome: 'inaccessible', completeness: 'unsuccessful', relationship: null, retrieved_at: null }),
]

function view(overrides: Partial<ResearchViewOut> = {}): ResearchViewOut {
  return {
    kind: 'research',
    record_request_id: 'req-research',
    stop_reason: 'retrieval_limit',
    continuation_available: true,
    summary: 'Use `load_in_4bit=True` to fit 8 GB.',
    documented: [
      {
        claim: 'CLM is an 8.2B reranker.',
        assumptions: [],
        citations: [
          { source_number: 1, passage_id: 'e1:p2' },
          { source_number: 1, passage_id: 'e1:p1' },
          { source_number: 1, passage_id: 'e1:p2' },
          { source_number: 2, passage_id: 'e2:p1' },
        ],
      },
      {
        claim: 'It loads with `device_map="auto"`.',
        assumptions: [],
        citations: [
          { source_number: 3, passage_id: 'e3:p1' },
          { source_number: 99, passage_id: 'missing' },
        ],
      },
    ],
    estimates: [
      {
        claim: 'It fits 8 GB.',
        assumptions: ['4-bit quantisation', 'batch size 1'],
        citations: [{ source_number: 4, passage_id: 'e4:p1' }],
      },
    ],
    qualifications: ['Only the model card was read.'],
    unresolved_gap: 'Longer contexts were not tested.',
    limitations: ['No benchmark was run.'],
    sources: SOURCES,
    evidence_at: null,
    ...overrides,
  }
}

const INPUT: ResearchViewInput = {
  lang: 'en',
  ref: { digestId: 15, rank: 3, title: '#3', lang: 'en' },
  retrieves: true,
  requestKind: 'research',
  continuesMessageId: null,
}

describe('toResearchViewVm', () => {
  it('maps a research reply, with one citation per source and its cited passages', () => {
    const vm = toResearchViewVm(view(), INPUT)

    expect(vm).toEqual({
      lang: 'en',
      ref: { digestId: 15, rank: 3, title: '#3', lang: 'en' },
      recordRequestId: 'req-research',
      saved: false,
      ask: false,
      continuesMessageId: null,
      continuationAvailable: true,
      summary: 'Use `load_in_4bit=True` to fit 8 GB.',
      applicationSummary: null,
      documented: [
        {
          key: 'doc0',
          claim: 'CLM is an 8.2B reranker.',
          assumptions: [],
          citations: [
            {
              number: 1,
              passages: [
                'The model can be loaded in 4-bit with bitsandbytes.',
                'CLM-v0.1-8B is an 8.2B-parameter reranker.',
              ],
            },
            { number: 2, passages: ['"max_position_embeddings": 40960'] },
          ],
        },
        {
          key: 'doc1',
          claim: 'It loads with `device_map="auto"`.',
          assumptions: [],
          citations: [{ number: 3, passages: ['Load with device_map="auto".'] }],
        },
      ],
      estimates: [
        {
          key: 'est0',
          claim: 'It fits 8 GB.',
          assumptions: ['4-bit quantisation', 'batch size 1'],
          citations: [{ number: 4, passages: ['Qwen3-8B, number of parameters: 8.2B.'] }],
        },
      ],
      qualifications: ['Only the model card was read.'],
      unresolvedGap: 'Longer contexts were not tested.',
      limitations: ['No benchmark was run.'],
      sources: SOURCES.map(toResearchSourceVm),
      sourceCountLine: '3 read · 1 read in part · 2 not read',
      stopLine: 'Stopped at the limit of 6 reads.',
      evidenceAt: null,
    })
  })

  it('replaces a missing answer with what the sources were, and no conclusion', () => {
    const vm = toResearchViewVm(
      view({ summary: null, documented: [], estimates: [], qualifications: [], unresolved_gap: null }),
      INPUT,
    )

    expect(vm.summary).toBeNull()
    expect(vm.applicationSummary).toBe(
      'No answer was produced. Sources: 3 read · 1 read in part · 2 not read.',
    )
    expect(vm.documented).toEqual([])
    expect(vm.estimates).toEqual([])

    const none = toResearchViewVm(view({ summary: null, sources: [] }), INPUT)
    expect(none.applicationSummary).toBe('No answer was produced and no sources were read.')
  })

  it('marks a saved-evidence reply and a saved question', () => {
    const saved = toResearchViewVm(view({ kind: 'saved', continuation_available: false }), {
      ...INPUT,
      retrieves: false,
      requestKind: 'reanswer',
      continuesMessageId: 12,
    })
    expect(saved.saved).toBe(true)
    expect(saved.ask).toBe(false)
    expect(saved.continuesMessageId).toBe(12)

    const asked = toResearchViewVm(view({ kind: 'saved' }), {
      ...INPUT,
      lang: 'zh-CN',
      retrieves: false,
      requestKind: 'saved_question',
    })
    expect(asked.saved).toBe(true)
    expect(asked.ask).toBe(true)
    expect(asked.lang).toBe('zh-CN')
  })

  it('keeps the evidence time and a normal stop as they are', () => {
    const vm = toResearchViewVm(
      view({ stop_reason: 'model_stop', continuation_available: false, evidence_at: '2026-10-01T20:04:00Z' }),
      INPUT,
    )

    expect(vm.stopLine).toBeNull()
    expect(vm.continuationAvailable).toBe(false)
    expect(vm.evidenceAt).toBe('2026-10-01T20:04:00Z')
  })
})

describe('textSegments', () => {
  it('turns backticked spans into code and leaves the rest as text', () => {
    expect(textSegments('Use `load_in_4bit=True` and `device_map="auto"` to load.')).toEqual([
      { text: 'Use ', kind: 'text' },
      { text: 'load_in_4bit=True', kind: 'code' },
      { text: ' and ', kind: 'text' },
      { text: 'device_map="auto"', kind: 'code' },
      { text: ' to load.', kind: 'text' },
    ])
  })

  it('turns **bold** spans into strong and keeps a ** inside code literal', () => {
    expect(textSegments('阿里 **ATH** 团队，从 **30 秒**升至 `HappyWan`')).toEqual([
      { text: '阿里 ', kind: 'text' },
      { text: 'ATH', kind: 'strong' },
      { text: ' 团队，从 ', kind: 'text' },
      { text: '30 秒', kind: 'strong' },
      { text: '升至 ', kind: 'text' },
      { text: 'HappyWan', kind: 'code' },
    ])
    expect(textSegments('`a **b** c`')).toEqual([{ text: 'a **b** c', kind: 'code' }])
  })

  it('splits text into paragraphs at blank lines, dropping empty ones', () => {
    expect(textParagraphs('a\n\nb\n \nc')).toEqual(['a', 'b', 'c'])
    expect(textParagraphs('one line\nstill one')).toEqual(['one line\nstill one'])
    expect(textParagraphs('')).toEqual([])
  })

  it('leaves unmatched ** and single * or _ as plain text', () => {
    expect(textSegments('**')).toEqual([{ text: '**', kind: 'text' }])
    expect(textSegments('****')).toEqual([{ text: '****', kind: 'text' }])
    expect(textSegments('5 * 3 * 2 and snake_case_name')).toEqual([
      { text: '5 * 3 * 2 and snake_case_name', kind: 'text' },
    ])
  })

  it('leaves an unmatched or empty backtick pair as text', () => {
    expect(textSegments('a ` b')).toEqual([{ text: 'a ` b', kind: 'text' }])
    expect(textSegments('``')).toEqual([{ text: '``', kind: 'text' }])
    expect(textSegments('')).toEqual([])
  })
})
