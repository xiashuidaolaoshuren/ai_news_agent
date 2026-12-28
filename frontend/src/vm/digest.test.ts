import { describe, expect, it } from 'vitest'

import type {
  DigestEntryView,
  DigestView,
  JuyaDigestEntryView,
  SourceKind,
} from '@/api/generated/types.gen'
import { toDigestVm, toSectionsVm, toWarningVm } from '@/vm'
import { sourceKind } from '@/vm/run'

function entry(kind: SourceKind, rank: number, id?: string): DigestEntryView {
  return {
    source_kind: kind as DigestEntryView['source_kind'],
    source_id: id ?? `${kind}-${rank}`,
    title: `${kind} item ${rank}`,
    source_name: kind,
    source_url: `https://example.com/${rank}`,
    summary: 's',
    why_it_matters: 'w',
    background_knowledge: 'b',
    follow_up_action: 'read',
    display_rank: rank,
  }
}

describe('toSectionsVm', () => {
  it('groups contiguous runs of one source kind', () => {
    const sections = toSectionsVm([
      entry('juya', 1),
      entry('juya', 2),
      entry('github', 3),
      entry('github', 4),
      entry('github', 5),
      entry('huggingface', 6),
    ])

    expect(sections.map((section) => section.kind)).toEqual([
      'juya',
      'github',
      'huggingface',
    ])
    expect(sections[0]?.count).toBe(2)
    expect(sections[1]?.count).toBe(3)
    expect(sections[2]?.count).toBe(1)
  })

  it('uses the first and last display rank of the run as the range', () => {
    const sections = toSectionsVm([
      entry('github', 4),
      entry('github', 5),
      entry('github', 6),
    ])

    expect(sections[0]?.rangeStart).toBe(4)
    expect(sections[0]?.rangeEnd).toBe(6)
  })

  it('splits interleaved kinds into separate sections and keeps ranges continuous', () => {
    const sections = toSectionsVm([
      entry('juya', 1),
      entry('github', 2),
      entry('juya', 3),
      entry('github', 4),
    ])

    expect(sections.map((section) => [section.kind, section.rangeStart, section.rangeEnd])).toEqual([
      ['juya', 1, 1],
      ['github', 2, 2],
      ['juya', 3, 3],
      ['github', 4, 4],
    ])
  })

  it('labels each section with the source name and subtitle', () => {
    const sections = toSectionsVm([
      entry('juya', 1),
      entry('github', 2),
      entry('huggingface', 3),
      entry('openrouter', 4),
      entry('zhihu', 5),
    ])

    expect(sections.map((section) => [section.label, section.subtitle])).toEqual([
      ['Juya', '橘鸦 AI 早报'],
      ['GitHub', 'Trending repositories'],
      ['Hugging Face', 'Trending models'],
      ['OpenRouter', 'Models you can call'],
      ['Zhihu', null],
    ])
  })

  it('returns no sections for no entries', () => {
    expect(toSectionsVm([])).toEqual([])
  })

  it('maps the run-progress connector name for every kind', () => {
    expect(sourceKind('openrouter')).toBe('openrouter')
    expect(sourceKind('bilibili')).toBe('bilibili')
    expect(sourceKind('unknown-source')).toBeNull()
  })
})

function juyaEntry(
  title: string,
  rank: number,
  overrides: Partial<JuyaDigestEntryView> = {},
): JuyaDigestEntryView {
  return {
    source_kind: 'juya',
    source_id: `juya-${rank}`,
    title,
    source_name: 'Juya',
    source_url: 'https://daily.juya.uk',
    summary: 's',
    why_it_matters: 'w',
    background_knowledge: 'b',
    follow_up_action: 'read',
    display_rank: rank,
    item_type: 'story',
    ...overrides,
  }
}

describe('Juya issue grouping', () => {
  it('groups stories under one issue cover', () => {
    const issue = {
      id: 'juya-2026-10-01',
      date: '2026-10-01',
      url: 'https://daily.juya.uk/2026-10-01',
      cover_url: 'https://daily.juya.uk/cover.png',
      lead_title: 'Google 发布 Gemini 4 Argon',
    }
    const sections = toSectionsVm([
      juyaEntry('Google 发布 Gemini 4 Argon', 1, {
        issue,
        story: { number: 1, section: 'Headlines', original_url: 'https://example.com/1' },
      }),
      juyaEntry('蚂蚁百灵发布 Ling 3.1 flash', 2, {
        issue,
        story: { number: 4, section: 'Model releases', original_url: 'https://example.com/4' },
      }),
    ])

    expect(sections[0]?.juyaIssues).toHaveLength(1)
    const group = sections[0]?.juyaIssues?.[0]
    expect(group?.issueId).toBe('juya-2026-10-01')
    expect(group?.coverUrl).toBe('https://daily.juya.uk/cover.png')
    expect(group?.coverAlt).toBe('Google 发布 Gemini 4 Argon')
    expect(group?.leadTitle).toBe('Google 发布 Gemini 4 Argon')
    expect(group?.stories).toHaveLength(2)
    expect(group?.stories[0]?.juya).toEqual({
      topic: 'Headlines',
      originalUrl: 'https://example.com/1',
      storyNumber: 1,
      background: 'b',
    })
    expect(group?.stories[1]?.juya).toEqual({
      topic: 'Model releases',
      originalUrl: 'https://example.com/4',
      storyNumber: 4,
      background: 'b',
    })
    expect(group?.stories.map((story) => story.rank)).toEqual([1, 2])
    expect(group?.stories.map((story) => story.juya?.storyNumber)).toEqual([1, 4])
    expect(sections[0]?.rangeEnd).toBe(2)
  })

  it('keeps the digest display rank when the bulletin numbers differ', () => {
    const sections = toSectionsVm([
      juyaEntry('A', 6, { story: { number: 1, section: 'Headlines' } }),
      juyaEntry('B', 7, { story: { number: 4, section: 'Model releases' } }),
    ])

    expect(sections[0]?.rangeStart).toBe(6)
    expect(sections[0]?.rangeEnd).toBe(7)
    expect(sections[0]?.entries.map((entry) => entry.rank)).toEqual([6, 7])
    expect(sections[0]?.entries.map((entry) => entry.juya?.storyNumber)).toEqual([1, 4])
  })

  it('has no story number for a Juya entry that is not a story', () => {
    const sections = toSectionsVm([juyaEntry('A', 1)])

    expect(sections[0]?.entries[0]?.rank).toBe(1)
    expect(sections[0]?.entries[0]?.juya?.storyNumber).toBeNull()
  })

  it('turns a blank Juya background into null', () => {
    const sections = toSectionsVm([juyaEntry('A', 1, { background_knowledge: '   ' })])

    expect(sections[0]?.entries[0]?.juya?.background).toBeNull()
  })

  it('builds the eyebrow from the issue date with no issue number', () => {
    const sections = toSectionsVm([
      juyaEntry('A', 1, {
        issue: { id: 'i1', date: '2026-10-01', cover_url: 'https://x.example/c.png' },
      }),
    ])

    expect(sections[0]?.juyaIssues?.[0]?.eyebrow).toBe('AI 早报 · 2026-10-01')
    expect(sections[0]?.juyaIssues?.[0]?.eyebrow).not.toMatch(/No\.|#\d/)
  })

  it('omits the date from the eyebrow when the issue has none', () => {
    const sections = toSectionsVm([juyaEntry('A', 1, { issue: { id: 'i1' } })])

    expect(sections[0]?.juyaIssues?.[0]?.eyebrow).toBe('AI 早报')
  })

  it('keeps separate groups for separate issues in order', () => {
    const sections = toSectionsVm([
      juyaEntry('A', 1, {
        issue: { id: 'i1', date: '2026-10-01', cover_url: 'https://x.example/1.png' },
      }),
      juyaEntry('B', 2, {
        issue: { id: 'i2', date: '2026-09-21', cover_url: 'https://x.example/2.png' },
      }),
    ])

    expect(sections[0]?.juyaIssues?.map((group) => group.issueId)).toEqual(['i1', 'i2'])
    expect(sections[0]?.juyaIssues?.map((group) => group.eyebrow)).toEqual([
      'AI 早报 · 2026-10-01',
      'AI 早报 · 2026-09-21',
    ])
  })

  it('falls back to one coverless group when stories carry no issue id', () => {
    const sections = toSectionsVm([juyaEntry('A', 1), juyaEntry('B', 2)])

    expect(sections[0]?.juyaIssues).toHaveLength(1)
    expect(sections[0]?.juyaIssues?.[0]?.coverUrl).toBeNull()
    expect(sections[0]?.juyaIssues?.[0]?.eyebrow).toBe('AI 早报')
    expect(sections[0]?.juyaIssues?.[0]?.stories).toHaveLength(2)
  })

  it('rewrites a demo issue cover onto the page origin', () => {
    const sections = toSectionsVm([
      juyaEntry('A', 1, {
        issue: {
          id: 'i1',
          date: '2026-10-01',
          cover_url: 'https://demo-assets.local/previews/juya-cover-20261001.png',
        },
      }),
    ])

    expect(sections[0]?.juyaIssues?.[0]?.coverUrl).toBe(
      `${window.location.origin}/demo/previews/juya-cover-20261001.png`,
    )
  })

  it('never keeps a non-http cover or story url', () => {
    const sections = toSectionsVm([
      juyaEntry('A', 1, {
        issue: { id: 'i1', date: '2026-10-01', cover_url: 'javascript:alert(1)' },
        story: { number: 1, section: 'Headlines', original_url: 'javascript:alert(1)' },
      }),
    ])

    expect(sections[0]?.juyaIssues?.[0]?.coverUrl).toBeNull()
    expect(sections[0]?.juyaIssues?.[0]?.stories[0]?.juya?.originalUrl).toBeNull()
  })
})

describe('toDigestVm', () => {
  const digest = {
    generated_at: '2026-10-01T20:04:00Z',
    entries: [entry('juya', 1), entry('github', 2), entry('github', 3), entry('huggingface', 4)],
  }

  it('builds the dN ref, item count, and sections', () => {
    const vm = toDigestVm({ digest, digestId: 15 })

    expect(vm.ref).toBe('d15')
    expect(vm.generatedAt).toBe('2026-10-01T20:04:00Z')
    expect(vm.itemCount).toBe(4)
    expect(vm.sections.map((section) => section.kind)).toEqual([
      'juya',
      'github',
      'huggingface',
    ])
    expect(vm.warnings).toEqual([])
  })

  it('has a null ref when the digest id is unknown', () => {
    expect(toDigestVm({ digest, digestId: null }).ref).toBeNull()
    expect(toDigestVm({ digest }).ref).toBeNull()
  })

  it('counts a widened OpenRouter window as returned without a no-items warning', () => {
    const vm = toDigestVm({
      digest: {
        generated_at: '2026-10-01T20:04:00Z',
        entries: [entry('openrouter', 1)],
      },
      digestId: 20,
      connectorNames: ['openrouter'],
      warnings: [
        {
          connector: 'openrouter',
          code: 'window_widened',
          message: 'No models matched the requested window; showing matching listings from the last 7 days instead.',
        },
      ],
    })

    expect(vm.sourcesReturned).toBe(1)
    expect(vm.sourcesTotal).toBe(1)
    expect(vm.warnings.map((warning) => warning.code)).toEqual(['window_widened'])
  })

  it('announces a requested source that returned nothing', () => {
    const vm = toDigestVm({
      digest: {
        generated_at: '2026-10-01T20:04:00Z',
        entries: [entry('juya', 1), entry('huggingface', 2)],
      },
      digestId: 15,
      connectorNames: ['juya', 'huggingface', 'openrouter'],
    })

    expect(vm.warnings).toEqual([
      {
        source: 'openrouter',
        label: 'OpenRouter',
        code: 'no_items',
        message:
          'Connector returned no items for this request. Other sources completed normally.',
      },
    ])
    expect(vm.sourcesReturned).toBe(2)
    expect(vm.sourcesTotal).toBe(3)
  })

  it('keeps the real warnings first and adds the empty ones in request order', () => {
    const vm = toDigestVm({
      digest,
      digestId: 15,
      connectorNames: ['zhihu', 'openrouter', 'juya'],
      warnings: [{ connector: 'zhihu', code: 'timeout', message: 'Request timed out.' }],
    })

    expect(vm.warnings.map((warning) => warning.source)).toEqual(['zhihu', 'openrouter'])
    expect(vm.warnings[1]?.code).toBe('no_items')
  })

  it('counts sources returned against the requested sources', () => {
    const vm = toDigestVm({
      digest,
      digestId: 15,
      connectorNames: ['juya', 'huggingface', 'github', 'zhihu', 'bilibili'],
      warnings: [
        { connector: 'zhihu', code: 'no_items', message: 'Connector returned no items.' },
        { connector: 'bilibili', code: 'timeout', message: 'Request timed out.' },
      ],
    })

    expect(vm.sourcesReturned).toBe(3)
    expect(vm.sourcesTotal).toBe(5)
    expect(vm.warnings).toHaveLength(2)
  })

  it('falls back to entry kinds and warnings when the session has no preference', () => {
    const vm = toDigestVm({
      digest,
      digestId: 15,
      connectorNames: null,
      warnings: [{ connector: 'zhihu', code: 'no_items', message: 'No items.' }],
    })

    expect(vm.sourcesReturned).toBe(3)
    expect(vm.sourcesTotal).toBe(4)
  })

  it('handles an empty digest', () => {
    const vm = toDigestVm({
      digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
      digestId: 12,
    })

    expect(vm.itemCount).toBe(0)
    expect(vm.sections).toEqual([])
    expect(vm.sourcesReturned).toBe(0)
    expect(vm.sourcesTotal).toBe(0)
  })
})

describe('toWarningVm', () => {
  it('labels the warning with the source display name', () => {
    expect(
      toWarningVm({
        connector: 'huggingface',
        code: 'owner_profile_unavailable',
        message: 'Owner profile could not be fetched.',
        detail: 'rate limited',
      }),
    ).toEqual({
      source: 'huggingface',
      label: 'Hugging Face',
      code: 'owner_profile_unavailable',
      message: 'Owner profile could not be fetched.',
    })
  })

  it('falls back to the raw connector name for an unknown source', () => {
    expect(
      toWarningVm({ connector: 'mystery', code: 'x', message: 'Something happened.' }),
    ).toMatchObject({ source: 'mystery', label: 'mystery' })
  })
})

describe('digest language', () => {
  it('localizes section subtitles, the digest language, and the no-items notice', () => {
    const vm = toDigestVm({
      digest: {
        generated_at: '2026-10-01T20:04:00Z',
        entries: [{ ...entry('huggingface', 1), output_language: 'zh-CN' }],
      } as DigestView,
      connectorNames: ['huggingface', 'github'],
    })

    expect(vm.lang).toBe('zh-CN')
    expect(vm.sections[0]?.lang).toBe('zh-CN')
    expect(vm.sections[0]?.subtitle).toBe('热门模型')
    expect(vm.warnings).toEqual([
      expect.objectContaining({
        source: 'github',
        message: '本次请求没有返回条目，其他来源已正常完成。',
      }),
    ])
  })

  it('keeps English chrome when any entry is English', () => {
    const vm = toDigestVm({
      digest: {
        generated_at: '2026-10-01T20:04:00Z',
        entries: [
          { ...entry('juya', 1), output_language: 'zh-CN' },
          { ...entry('github', 2), output_language: 'en' },
        ],
      } as DigestView,
    })

    expect(vm.lang).toBe('en')
  })
})

describe('toDigestVm scheduled times', () => {
  const base = { generated_at: '2026-09-16T09:40:00Z', entries: [] }

  it('carries the scheduled and collection times of a scheduled digest', () => {
    const vm = toDigestVm({
      digest: {
        ...base,
        scheduled_for: '2026-09-16T08:00:00+00:00',
        collected_at: '2026-09-16T09:40:00+00:00',
      },
    })

    expect(vm.schedule).toEqual({
      scheduledFor: '2026-09-16T08:00:00+00:00',
      collectedAt: '2026-09-16T09:40:00+00:00',
    })
  })

  it('carries the schedule zone of a scheduled digest', () => {
    const vm = toDigestVm({
      digest: {
        ...base,
        scheduled_for: '2026-09-16T00:00:00+00:00',
        collected_at: null,
        schedule_timezone: 'Asia/Shanghai',
      },
    })

    expect(vm.schedule?.timezone).toBe('Asia/Shanghai')
  })

  it('leaves an interactive digest without schedule times', () => {
    const vm = toDigestVm({ digest: { ...base, scheduled_for: null, collected_at: null } })

    expect(vm.schedule).toBeUndefined()
  })
})
