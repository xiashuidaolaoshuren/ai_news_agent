import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import DigestReply from '@/components/thread/DigestReply.vue'
import { digestVm, githubEntry, juyaEntry, juyaIssue, sectionVm, warningVm } from '@/components/thread/vm-builders'
import type { RepeatVm } from '@/vm/session'
import type { RefVm } from '@/vm/types'

const REPEAT: RepeatVm = {
  userMessageId: 7,
  text: 'What shipped?',
  summary: 'GitHub · 5 per source · past week · English',
  sources: ['github'],
  perSource: 5,
}

describe('DigestReply', () => {
  it('shows the digest reference, time, item count, and source tally', () => {
    const wrapper = mount(DigestReply, { props: { digest: digestVm() } })
    const head = wrapper.get('.digest-head')

    expect(head.get('h2').text()).toBe('Digest')
    expect(head.get('.ref').text()).toBe('d15')
    expect(head.text()).toContain('Oct 1, 2026 · 20:04')
    expect(head.text()).toContain('5 items')
    expect(head.text()).toContain('2 of 3 sources returned results')
  })

  it('omits the reference badge when the digest has no id', () => {
    const wrapper = mount(DigestReply, { props: { digest: digestVm({ ref: null }) } })

    expect(wrapper.find('.ref').exists()).toBe(false)
  })

  it('renders one alert per connector warning', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          warnings: [
            warningVm(),
            warningVm({
              source: 'bilibili',
              label: 'Bilibili',
              code: 'timeout',
              message: 'Request timed out. 0 of 5 items returned.',
            }),
          ],
        }),
      },
    })
    const alerts = wrapper.findAll('[role="alert"]')

    expect(alerts).toHaveLength(2)
    expect(alerts[0]!.text()).toContain('GitHub connector:')
    expect(alerts[0]!.text()).toContain('other sources completed normally')
    expect(alerts[1]!.text()).toContain('Bilibili connector:')
  })

  it('shows an OpenRouter window fallback as information rather than a failure', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          warnings: [
            warningVm({
              source: 'openrouter',
              label: 'OpenRouter',
              code: 'window_widened',
              message:
                'No models matched the requested window; showing matching listings from the last 7 days instead.',
            }),
          ],
        }),
      },
    })

    const notice = wrapper.get('[data-od-id="connector-warning-openrouter"]')
    expect(notice.classes()).toContain('alert-info')
    expect(notice.attributes('role')).toBe('status')
    expect(notice.text()).toContain('OpenRouter:')
    expect(notice.text()).not.toContain('OpenRouter connector:')
    expect(notice.text()).toContain('showing matching listings from the last 7 days instead')
    expect(notice.find('button').exists()).toBe(false)
  })

  it('opens that connector settings from its warning', async () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          warnings: [
            warningVm(),
            warningVm({ source: 'bilibili', label: 'Bilibili', code: 'timeout' }),
          ],
        }),
      },
    })

    const github = wrapper.get('[data-od-id="connector-warning-github"]')
    const button = github.get('button.act')
    expect(button.text()).toBe('GitHub settings')
    await button.trigger('click')

    expect(wrapper.emitted('openSettings')).toEqual([['github']])
    // Bilibili has no settings section, so its warning stays text only.
    expect(
      wrapper.get('[data-od-id="connector-warning-bilibili"]').find('button').exists(),
    ).toBe(false)
  })

  it('renders one section per digest section with its head range', () => {
    const wrapper = mount(DigestReply, {
      props: { digest: digestVm({ sections: [sectionVm({ count: 5, rangeStart: 1, rangeEnd: 5 })] }) },
    })

    expect(wrapper.findAll('.section')).toHaveLength(1)
    expect(wrapper.get('.section-head').text()).toContain('GitHub')
    expect(wrapper.get('.section-head').text()).toContain('Trending repositories')
    expect(wrapper.get('.section-head').text()).toContain('5 items')
    expect(wrapper.get('.section-head').text()).toContain('#1–5')
  })

  it('lists the section entries in order under the section head', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          sections: [
            sectionVm({
              count: 2,
              rangeStart: 1,
              rangeEnd: 2,
              entries: [
                githubEntry({ rank: 1 }),
                githubEntry({ key: 'github:2', rank: 2, title: 'mattpocock/skills' }),
              ],
            }),
          ],
        }),
      },
    })
    const rows = wrapper.findAll('.entries .entry')

    expect(rows).toHaveLength(2)
    expect(rows[0]!.get('.rank').text()).toBe('#1')
    expect(rows[1]!.get('.rank').text()).toBe('#2')
  })

  it('groups Juya stories under one issue cover with the lead title as alt', () => {
    const stories = [
      juyaEntry({ rank: 1 }),
      juyaEntry({ key: 'juya:2', rank: 2, title: '哔哩哔哩发布并开源 Index Translate' }),
    ]
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          itemCount: 2,
          sections: [
            sectionVm({
              kind: 'juya',
              label: 'Juya',
              subtitle: '橘鸦 AI 早报',
              count: 2,
              rangeStart: 1,
              rangeEnd: 2,
              entries: stories,
              juyaIssues: [juyaIssue({ stories })],
            }),
          ],
        }),
      },
    })

    expect(wrapper.findAll('.issue')).toHaveLength(1)
    expect(wrapper.get('.issue .eyebrow').text()).toBe('AI 早报 · 2026-10-01')
    expect(wrapper.get('.issue img').attributes('src')).toBe(
      'https://cdn.test/juya-cover-20261001.png',
    )
    expect(wrapper.get('.issue img').attributes('alt')).toBe('Google 发布 Gemini 4 Argon')
    expect(wrapper.get('.issue .ext').attributes('href')).toBe('https://daily.juya.uk')
    expect(wrapper.findAll('.entries .entry')).toHaveLength(2)
    expect(wrapper.get('.issue-meta').text()).toContain('Lead story')
  })

  it('omits the Lead story label when the issue has no lead title', () => {
    const stories = [juyaEntry({ rank: 1 })]
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          sections: [
            sectionVm({
              kind: 'juya',
              label: 'Juya',
              subtitle: '橘鸦 AI 早报',
              count: 1,
              rangeStart: 1,
              rangeEnd: 1,
              entries: stories,
              juyaIssues: [juyaIssue({ leadTitle: null, coverAlt: null, stories })],
            }),
          ],
        }),
      },
    })

    expect(wrapper.get('.issue-meta').text()).not.toContain('Lead story')
  })

  it('shows the story topic and the original link on a Juya story row', () => {
    const story = juyaEntry({
      rank: 1,
      juya: {
        topic: 'Headlines',
        originalUrl: 'https://original.test/story-1',
        storyNumber: 1,
        background: null,
      },
    })
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          sections: [
            sectionVm({
              kind: 'juya',
              label: 'Juya',
              subtitle: '橘鸦 AI 早报',
              count: 1,
              rangeStart: 1,
              rangeEnd: 1,
              entries: [story],
              juyaIssues: [juyaIssue({ stories: [story] })],
            }),
          ],
        }),
      },
    })
    const row = wrapper.get('.entries .entry')

    expect(row.get('.entry-src').text()).toContain('Headlines')
    expect(row.get('.entry-src .ext').attributes('href')).toBe('https://original.test/story-1')
  })

  it('shows the OpenRouter spec block, New model label, and free-token badge after the link', () => {
    const free = githubEntry({
      key: 'openrouter:1',
      kind: 'openrouter',
      title: 'Meta: Llama 3.3 70B Instruct (free)',
      sourceName: 'OpenRouter',
      host: 'openrouter.ai',
      url: 'https://openrouter.ai/meta-llama/llama-3.3-70b-instruct:free',
      spec: [
        { label: 'Context', value: '128,000 tokens' },
        { label: 'Input / 1M tokens', value: '$0.00' },
        { label: 'Output / 1M tokens', value: '$0' },
      ],
      badge: 'Free token pricing',
    })
    const priced = githubEntry({
      key: 'openrouter:2',
      kind: 'openrouter',
      rank: 2,
      title: 'Anthropic: Claude Sonnet 4',
      sourceName: 'OpenRouter',
      host: 'openrouter.ai',
      spec: [
        { label: 'Context', value: '200,000 tokens' },
        { label: 'Input / 1M tokens', value: '$3.00' },
        { label: 'Output / 1M tokens', value: '$15.00' },
      ],
    })
    const bare = githubEntry({
      key: 'openrouter:3',
      kind: 'openrouter',
      rank: 3,
      title: 'Unpriced listing',
      sourceName: 'OpenRouter',
      host: 'openrouter.ai',
    })
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          itemCount: 2,
          sections: [
            sectionVm({
              kind: 'openrouter',
              label: 'OpenRouter',
              subtitle: 'Models you can call',
              count: 2,
              rangeStart: 1,
              rangeEnd: 3,
              entries: [free, priced, bare],
            }),
          ],
        }),
      },
    })
    const rows = wrapper.findAll('.entries .entry')

    const freeSpec = rows[0]!.findAll('.entry-body.spec dt').map((dt) => dt.text())
    expect(freeSpec).toEqual(['Context', 'Input / 1M tokens', 'Output / 1M tokens'])
    expect(rows[0]!.get('.entry-src').text()).toContain('New model')
    expect(rows[0]!.get('.entry-src').text()).not.toContain('128,000 tokens')

    const badge = rows[0]!.get('.badge-ok')
    expect(badge.text()).toBe('Free token pricing')
    expect(badge.element.previousElementSibling?.classList.contains('ext')).toBe(true)
    expect(rows[0]!.find('.free-chip').exists()).toBe(false)

    expect(rows[1]!.find('.entry-body.spec').exists()).toBe(true)
    expect(rows[1]!.find('.badge-ok').exists()).toBe(false)

    expect(rows[2]!.find('.entry-body.spec').exists()).toBe(false)
    expect(rows[2]!.find('.badge-ok').exists()).toBe(false)
  })

  it('shows the Related chip on a non-Hugging-Face row and emits its rank', async () => {
    const entry = githubEntry({ relatedRanks: [2] })
    const d = digestVm({
      itemCount: 2,
      sections: [
        sectionVm({
          kind: 'github',
          label: 'GitHub',
          count: 2,
          rangeStart: 1,
          rangeEnd: 2,
          entries: [entry, githubEntry({ key: 'gh:2', rank: 2, title: 'Other' })],
        }),
      ],
    })
    const wrapper = mount(DigestReply, { props: { digest: d } })

    const chip = wrapper.get('[data-od-id="related-2"]')
    expect(chip.text()).toBe('Related: #2')

    await chip.trigger('click')

    expect(wrapper.emitted('goto-related')).toEqual([
      [{ digestId: d.digestId ?? 15, rank: 2, title: '#2' }],
    ])
  })

  it('bubbles ask from an entry row up to the digest reply', async () => {    const d = digestVm()
    const wrapper = mount(DigestReply, { props: { digest: d } })
    const expected: RefVm = {
      digestId: d.digestId ?? 15,
      rank: 1,
      title: 'NVIDIA/OpenShell',
      lang: 'en',
    }

    const askBtn = wrapper
      .findAll('.entry-foot .link-btn')
      .find((b) => b.text().includes('Ask about this'))
    await askBtn!.trigger('click')

    expect(wrapper.emitted('ask')).toEqual([[expected]])
  })

  it('offers research on a session digest and forwards the entry', async () => {
    const wrapper = mount(DigestReply, { props: { digest: digestVm(), research: true } })
    const research = wrapper.get('[data-od-id^="research-"]')
    await research.trigger('click')

    expect(wrapper.emitted('research')).toEqual([
      [{ digestId: 15, rank: 1, title: 'NVIDIA/OpenShell', lang: 'en' }],
    ])

    const plain = mount(DigestReply, { props: { digest: digestVm() } })
    expect(plain.find('[data-od-id^="research-"]').exists()).toBe(false)
  })

  it('offers to run the stored request again and hides it without one', async () => {
    const withRepeat = mount(DigestReply, {
      props: { digest: digestVm(), repeat: REPEAT },
    })

    const foot = withRepeat.get('[data-od-id="digest-run-again"]')
    expect(foot.text()).toContain('Repeats the request behind d15')
    expect(foot.text()).toContain('GitHub · 5 per source · past week · English')

    await foot.get('button').trigger('click')

    expect(withRepeat.emitted('repeat')).toEqual([[REPEAT]])

    const without = mount(DigestReply, { props: { digest: digestVm() } })
    expect(without.find('[data-od-id="digest-run-again"]').exists()).toBe(false)
  })
})

describe('DigestReply language', () => {
  it('shows the head, tally, and repeat action in Chinese for a zh-CN digest', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          lang: 'zh-CN',
          sections: [sectionVm({ lang: 'zh-CN', subtitle: '热门仓库', entries: [githubEntry({ lang: 'zh-CN' })] })],
        }),
        repeat: REPEAT,
      },
    })

    expect(wrapper.get('.digest-head h2').text()).toBe('早报')
    expect(wrapper.get('.digest-head .digest-meta').text()).toContain('5 条 · 2/3 个来源有结果')
    expect(wrapper.get('[data-od-id="digest-run-again"] button').text()).toContain('重新运行')
    expect(wrapper.text()).not.toContain('Run again')
  })
})

describe('DigestReply language notices', () => {
  it('renders a zh-CN no-items notice without repeated or spaced punctuation', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          lang: 'zh-CN',
          warnings: [
            {
              source: 'openrouter',
              label: 'OpenRouter',
              code: 'no_items',
              message: '本次请求没有返回条目，其他来源已正常完成。',
            },
          ],
        }),
      },
    })

    const text = wrapper.get('[data-od-id="connector-warning-openrouter"] p').text()
    expect(text).toBe('OpenRouter 连接器：本次请求没有返回条目，其他来源已正常完成。')
  })

  it('renders a zh-CN window notice with no space after the colon', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          lang: 'zh-CN',
          warnings: [
            {
              source: 'openrouter',
              label: 'OpenRouter',
              code: 'window_widened',
              message: '所选时间范围内没有匹配的模型，已改为显示近 7 天的匹配列表。',
            },
          ],
        }),
      },
    })

    const text = wrapper.get('[data-od-id="connector-warning-openrouter"] p').text()
    expect(text).toBe('OpenRouter：所选时间范围内没有匹配的模型，已改为显示近 7 天的匹配列表。')
  })
})

describe('DigestReply scheduled digest', () => {
  const at = (day: number, hour: number, minute: number) =>
    new Date(2026, 8, day, hour, minute).toISOString()
  const meta = '[data-od-id="digest-scheduled-meta"]'
  const highlight = '[data-od-id="scheduled-digest-highlight"]'
  const scheduled = (collectedAt: string | null) =>
    digestVm({ schedule: { scheduledFor: at(16, 8, 0), collectedAt } })

  it('shows the scheduled and collection times separately when they differ', () => {
    const wrapper = mount(DigestReply, { props: { digest: scheduled(at(16, 9, 40)) } })
    const text = wrapper.get(meta).text()

    expect(text).toContain('Scheduled')
    expect(text).toContain('Scheduled for Sep 16, 08:00')
    expect(text).toContain('Collected 09:40')
    expect(text).toContain('5 saved items')
  })

  it('shows one time when collection ran on time', () => {
    const wrapper = mount(DigestReply, { props: { digest: scheduled(at(16, 8, 0)) } })

    expect(wrapper.get(meta).text()).not.toContain('Collected')
  })

  it('shows the seconds when collection ran later within the due minute', () => {
    const late = new Date(2026, 8, 16, 8, 0, 30).toISOString()
    const wrapper = mount(DigestReply, { props: { digest: scheduled(late) } })

    expect(wrapper.get(meta).text()).toContain('Collected 08:00:30')
  })

  it('treats sub-second drift as on time', () => {
    const drift = new Date(2026, 8, 16, 8, 0, 0, 400).toISOString()
    const wrapper = mount(DigestReply, { props: { digest: scheduled(drift) } })

    expect(wrapper.get(meta).text()).not.toContain('Collected')
  })

  it('dates a collection that ran on another day', () => {
    const wrapper = mount(DigestReply, { props: { digest: scheduled(at(17, 8, 0)) } })

    expect(wrapper.get(meta).text()).toContain('Collected Sep 17, 08:00')
  })

  it('reads a time without an offset as UTC', () => {
    const naive = at(16, 9, 40).replace('.000Z', '')
    const wrapper = mount(DigestReply, { props: { digest: scheduled(naive) } })

    expect(wrapper.get(meta).text()).toContain('Collected 09:40')
  })

  it('leaves an interactive digest head as it was', () => {
    const wrapper = mount(DigestReply, { props: { digest: digestVm(), newerExists: true } })

    expect(wrapper.find(meta).exists()).toBe(false)
    expect(wrapper.find(highlight).exists()).toBe(false)
    expect(wrapper.get('.digest-meta').text()).toContain('5 items')
  })

  it('is a highlight target only when a newer digest exists', () => {
    const digest = scheduled(at(16, 8, 0))

    expect(mount(DigestReply, { props: { digest } }).find(highlight).exists()).toBe(false)
    const newer = mount(DigestReply, { props: { digest, newerExists: true } })
    expect(newer.get(highlight).attributes('tabindex')).toBe('-1')
    expect(newer.get(highlight).find('.section').exists()).toBe(true)
  })
})

describe('scheduled times in the schedule zone', () => {
  const meta = '[data-od-id="digest-scheduled-meta"]'
  // Built in UTC, so the assertions hold in any browser zone.
  const utc = (day: number, hour: number, minute: number) =>
    new Date(Date.UTC(2026, 8, day, hour, minute)).toISOString()

  it('shows both times in the schedule zone and names the zone', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          schedule: {
            scheduledFor: utc(16, 0, 0),
            collectedAt: utc(16, 1, 40),
            timezone: 'Asia/Shanghai',
          },
        }),
      },
    })

    const text = wrapper.get(meta).text()
    expect(text).toContain('Scheduled for Sep 16, 08:00 GMT+8')
    expect(text).toContain('Collected 09:40')
  })

  it('dates a collection by the day in the schedule zone', () => {
    // 16:30 UTC is 00:30 the next day in Shanghai.
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          schedule: {
            scheduledFor: utc(16, 0, 0),
            collectedAt: utc(16, 16, 30),
            timezone: 'Asia/Shanghai',
          },
        }),
      },
    })

    expect(wrapper.get(meta).text()).toContain('Collected Sep 17, 00:30')
  })

  it('falls back to the browser zone when the zone name is not one it can read', () => {
    const wrapper = mount(DigestReply, {
      props: {
        digest: digestVm({
          schedule: {
            scheduledFor: utc(16, 0, 0),
            collectedAt: null,
            timezone: 'Not/A_Zone',
          },
        }),
      },
    })

    expect(wrapper.get(meta).text()).toContain('Scheduled for Sep')
  })
})
