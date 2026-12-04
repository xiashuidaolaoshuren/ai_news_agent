import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ResearchRunCard from '@/components/research/ResearchRunCard.vue'
import type { ResearchRunVm, RunVm } from '@/vm/run'

const RESEARCH: ResearchRunVm = {
  ref: { digestId: 15, rank: 3, title: 'Contrastive-LM', lang: 'en' },
  retrieves: true,
  lang: 'en',
  startedAtMs: 1000,
}

function run(overrides: Partial<RunVm> = {}): RunVm {
  return {
    mode: 'research',
    phase: 'fetching',
    headline: '',
    steps: [],
    finished: 0,
    total: 0,
    startedAt: '20:14:01',
    structured: false,
    fallbackStage: null,
    streamText: '',
    ended: false,
    reconnect: null,
    reconnectLeaving: false,
    research: RESEARCH,
    ...overrides,
  }
}

describe('ResearchRunCard', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('shows the target and a ticking elapsed time outside the polite region', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(25_000)
    const wrapper = mount(ResearchRunCard, { props: { run: run() } })

    expect(wrapper.text()).toContain('Researching')
    expect(wrapper.find('.run-title').text()).toContain('d15 #3')
    expect(wrapper.find('.run-title').text()).toContain('Contrastive-LM')

    const timer = wrapper.find('[role="timer"]')
    expect(timer.attributes('aria-live')).toBe('off')
    expect(timer.text()).toBe('0:24')
    expect(timer.element.closest('[aria-live="polite"]')).toBeNull()

    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.find('[role="timer"]').text()).toBe('0:25')

    // Cancel lives in the composer, never on this card.
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('does not repeat a target title that is only the rank', () => {
    const wrapper = mount(ResearchRunCard, {
      props: {
        run: run({ research: { ...RESEARCH, ref: { digestId: 15, rank: 3, title: '#3', lang: 'en' } } }),
      },
    })

    expect(wrapper.find('.run-title').text()).toContain('d15 #3')
    expect(wrapper.find('.run-title').text()).not.toContain('#3 #3')
  })

  it('says nothing is fetched for a saved-evidence answer', () => {
    const wrapper = mount(ResearchRunCard, {
      props: { run: run({ research: { ...RESEARCH, retrieves: false } }) },
    })

    expect(wrapper.text()).toContain('Answering from saved evidence')
    expect(wrapper.text()).toContain('Nothing is fetched.')
  })

  it('follows the entry language', () => {
    const wrapper = mount(ResearchRunCard, {
      props: { run: run({ research: { ...RESEARCH, lang: 'zh-CN' } }) },
    })

    expect(wrapper.text()).toContain('正在研究')
  })

  it('omits the elapsed time when the start is unknown', () => {
    vi.useFakeTimers()
    vi.setSystemTime(25_000)
    const wrapper = mount(ResearchRunCard, {
      props: { run: run({ research: { ...RESEARCH, startedAtMs: null } }) },
    })

    expect(wrapper.find('[role="timer"]').exists()).toBe(false)
  })

  it('shows no moving indicator with reduced motion', () => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    )
    const wrapper = mount(ResearchRunCard, { props: { run: run() } })

    expect(wrapper.find('.spin').exists()).toBe(false)
  })
})
