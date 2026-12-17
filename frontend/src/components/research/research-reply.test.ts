import { mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, ref, type Ref } from 'vue'

import ResearchReply from '@/components/research/ResearchReply.vue'
import type { ResearchSourceOut, ResearchViewOut } from '@/api/generated/types.gen'
import { toResearchViewVm, type ResearchViewInput, type ResearchViewVm } from '@/vm/research'

function source(overrides: Partial<ResearchSourceOut> = {}): ResearchSourceOut {
  return {
    number: 1,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B',
    read: true,
    outcome: 'retrieved',
    completeness: 'complete',
    relationship: 'original_source',
    publisher: null,
    retrieved_at: new Date(2026, 9, 1, 20, 4).toISOString(),
    snapshot_at: null,
    reused: false,
    passages: [],
    ...overrides,
  }
}

const SOURCES: ResearchSourceOut[] = [
  source({
    passages: [
      { passage_id: 'e1:p1', text: 'CLM-v0.1-8B is an 8.2B-parameter reranker.' },
      { passage_id: 'e1:p2', text: 'The model can be loaded in 4-bit with bitsandbytes.' },
    ],
  }),
  source({
    number: 2,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/blob/main/README.md',
    relationship: 'variant_maintainer',
    passages: [{ passage_id: 'e2:p1', text: 'Load with device_map="auto".' }],
  }),
  source({
    number: 3,
    url: 'https://huggingface.co/Qwen/Qwen3-8B',
    relationship: 'original_developer',
    completeness: 'truncated',
    passages: [{ passage_id: 'e3:p1', text: 'Qwen3-8B, number of parameters: 8.2B.' }],
  }),
  source({
    number: 4,
    url: 'https://blog.example.com/rerankers-on-8gb',
    read: false,
    outcome: 'refused',
    completeness: 'unsuccessful',
    relationship: null,
    retrieved_at: null,
  }),
  source({
    number: 5,
    url: 'https://huggingface.co/Contrastive-LM/CLM-v0.1-8B/discussions',
    read: false,
    outcome: 'inaccessible',
    completeness: 'unsuccessful',
    relationship: null,
    retrieved_at: null,
  }),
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
          { source_number: 1, passage_id: 'e1:p1' },
          { source_number: 1, passage_id: 'e1:p2' },
          { source_number: 2, passage_id: 'e2:p1' },
        ],
      },
    ],
    estimates: [
      {
        claim: 'It fits 8 GB.',
        assumptions: ['4-bit quantisation', 'batch size 1'],
        citations: [{ source_number: 3, passage_id: 'e3:p1' }],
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

function reply(
  overrides: Partial<ResearchViewOut> = {},
  input: Partial<ResearchViewInput> = {},
): ResearchViewVm {
  return toResearchViewVm(view(overrides), { ...INPUT, ...input })
}

const NOW = new Date(2026, 9, 1, 21, 0)

function mountReply(vm: ResearchViewVm) {
  return mount(ResearchReply, {
    props: { view: vm, messageId: 4, openCite: null, jump: null, now: () => NOW },
  })
}

describe('ResearchReply structure', () => {
  it('renders the answer in the prototype order, with no citation on the summary', () => {
    const wrapper = mountReply(reply())

    expect(wrapper.get('.ra-sum p').text()).toBe('Use load_in_4bit=True to fit 8 GB.')
    expect(wrapper.get('.ra-sum').find('button').exists()).toBe(false)
    expect(
      wrapper.findAll('.ra-body > [data-od-id]').map((block) => block.attributes('data-od-id')),
    ).toEqual([
      'research-documented',
      'research-estimates',
      'research-qualifications',
      'research-unresolved',
    ])
    expect(wrapper.findAll('.ra-body h3').map((heading) => heading.text())).toEqual([
      'Documented',
      'Estimates',
      'Qualifications',
      'Still unresolved',
    ])
    expect([...wrapper.get('section.ra').element.children].map((child) => child.className)).toEqual([
      'ra-body',
      'ra-disc',
      'ra-disc',
      'ra-foot',
    ])
    expect(
      wrapper.findAll('[data-od-id="research-documented"] .cite').map((button) => button.text()),
    ).toEqual(['[1]', '[2]'])
  })

  it('labels an estimate and lists its assumptions', () => {
    const wrapper = mountReply(reply())
    const estimates = wrapper.get('[data-od-id="research-estimates"]')

    expect(estimates.get('.ra-badge').text()).toBe('Estimate')
    expect(estimates.findAll('.ra-ass li').map((item) => item.text())).toEqual([
      '4-bit quantisation',
      'batch size 1',
    ])
    expect(wrapper.get('[data-od-id="research-documented"]').find('.ra-badge').exists()).toBe(false)
  })

  it('leaves out the sections a reply has nothing for', () => {
    const wrapper = mountReply(
      reply({ qualifications: [], unresolved_gap: null, limitations: [], estimates: [] }),
    )

    expect(
      wrapper.findAll('.ra-body > [data-od-id]').map((block) => block.attributes('data-od-id')),
    ).toEqual(['research-documented'])
    expect(wrapper.findAll('.ra-disc')).toHaveLength(1)
    expect(wrapper.get('[data-od-id="research-sources-toggle"]').text()).toContain(
      'Sources and evidence',
    )
  })

  it('shows claims and passages as text, with backticks as code', () => {
    const wrapper = mountReply(
      reply({
        documented: [
          {
            claim: 'Set <img src=x onerror="alert(1)"> and `load_in_4bit=True`.',
            assumptions: [],
            citations: [],
          },
        ],
        qualifications: ['<script>alert(1)</script>'],
        unresolved_gap: '<b>gap</b>',
      }),
    )

    const claim = wrapper.get('[data-od-id="research-documented"] p')
    expect(claim.text()).toBe('Set <img src=x onerror="alert(1)"> and load_in_4bit=True.')
    expect(claim.get('code').text()).toBe('load_in_4bit=True')
    expect(wrapper.get('[data-od-id="research-qualifications"]').text()).toContain(
      '<script>alert(1)</script>',
    )
    expect(wrapper.get('[data-od-id="research-unresolved"]').text()).toContain('<b>gap</b>')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('script').exists()).toBe(false)
    expect(wrapper.get('[data-od-id="research-unresolved"]').find('b').exists()).toBe(false)
  })

  it('lists every source with its number, host and path, status, relationship and read time', () => {
    const wrapper = mountReply(reply())
    const rows = wrapper.findAll('#src-4 .src-list li')

    expect(rows).toHaveLength(5)
    expect(rows[0]?.text()).toContain('[1]')
    expect(rows[0]?.text()).toContain('huggingface.co/Contrastive-LM/CLM-v0.1-8B')
    expect(rows[0]?.get('.s-st').text()).toBe('Read')
    expect(rows[0]?.text()).toContain('Original source')
    expect(rows[0]?.text()).toContain('Read today 20:04')
    expect(rows[1]?.text()).toContain('Variant maintainer docs')
    expect(rows[2]?.get('.s-st').text()).toBe('Read in part (truncated)')
    expect(rows[2]?.text()).toContain('Original developer docs')
    expect(rows[3]?.get('.s-st').text()).toBe('Refused (outside the approved scope)')
    expect(rows[4]?.get('.s-st').text()).toBe('Could not be opened')
  })

  it('keeps passage ids out of the DOM', () => {
    const html = mountReply(reply()).html()

    expect(html).not.toContain('e1:p1')
    expect(html).not.toContain('e1:p2')
    expect(html).not.toContain('e2:p1')
    expect(html).not.toContain('e3:p1')
  })

  it('starts with both disclosures closed and toggles each one', async () => {
    const wrapper = mountReply(reply())
    const sources = wrapper.get('[data-od-id="research-sources-toggle"]')
    const limitations = wrapper.get('[data-od-id="research-limitations-toggle"]')

    expect(sources.text()).toContain('2 read · 1 read in part · 2 not read')
    expect(sources.find('svg').exists()).toBe(true)
    expect(sources.attributes('aria-expanded')).toBe('false')
    expect(wrapper.get('#src-4').attributes('hidden')).toBeDefined()
    expect(limitations.attributes('aria-expanded')).toBe('false')
    expect(wrapper.get('#lim-4').attributes('hidden')).toBeDefined()

    await sources.trigger('click')
    expect(sources.attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('#src-4').attributes('hidden')).toBeUndefined()
    expect(wrapper.findAll('#src-4 .src-list li')).toHaveLength(5)
    expect(limitations.attributes('aria-expanded')).toBe('false')

    await limitations.trigger('click')
    expect(limitations.attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('#lim-4').text()).toContain('No benchmark was run.')

    await sources.trigger('click')
    expect(sources.attributes('aria-expanded')).toBe('false')
    expect(wrapper.get('#src-4').attributes('hidden')).toBeDefined()
  })

  it('opens the sources of a reply with no answer, and labels its summary', () => {
    const wrapper = mountReply(
      reply({
        summary: null,
        documented: [],
        estimates: [],
        qualifications: [],
        unresolved_gap: null,
      }),
    )

    expect(wrapper.get('.ra-sum .ra-badge').text()).toBe('Application summary')
    expect(wrapper.get('.ra-sum p').text()).toBe(
      'No answer was produced. Sources: 2 read · 1 read in part · 2 not read.',
    )
    expect(wrapper.get('[data-od-id="research-sources-toggle"]').attributes('aria-expanded')).toBe(
      'true',
    )
    expect(wrapper.get('#src-4').attributes('hidden')).toBeUndefined()
    expect(wrapper.get('[data-od-id="research-limitations-toggle"]').attributes('aria-expanded')).toBe(
      'false',
    )
    expect(wrapper.find('.ra-body > [data-od-id]').exists()).toBe(false)
  })

  it('shows its chrome in the entry language', () => {
    const wrapper = mountReply(reply({}, { lang: 'zh-CN' }))

    expect(wrapper.get('section.ra').attributes('lang')).toBe('zh-Hans')
    expect(wrapper.findAll('.ra-body h3').map((heading) => heading.text())).toEqual([
      '文档记载',
      '估算',
      '限定条件',
      '尚未解决',
    ])
    expect(wrapper.get('[data-od-id="research-estimates"] .ra-badge').text()).toBe('估算值')
    expect(wrapper.get('[data-od-id="research-sources-toggle"]').text()).toContain('来源与证据')
    expect(wrapper.get('[data-od-id="research-limitations-toggle"]').text()).toContain('局限')
  })
})

describe('ResearchSources link rules', () => {
  const NOTE = 'Not read, so this is not evidence that the information is absent.'

  function rows(sources: ResearchSourceOut[]) {
    return mountReply(reply({ sources })).findAll('#src-4 .src-list li')
  }

  it('links only a source that was read over http or https', () => {
    const [read, local, refused] = rows([
      source({ number: 1 }),
      source({ number: 2, url: 'file:///C:/docs/model-card.md' }),
      source({
        number: 3,
        url: 'https://blog.example.com/rerankers-on-8gb',
        read: false,
        outcome: 'refused',
        completeness: 'unsuccessful',
        relationship: null,
        retrieved_at: null,
      }),
    ])

    const link = read.get('a.hp')
    expect(link.attributes('href')).toBe('https://huggingface.co/Contrastive-LM/CLM-v0.1-8B')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener')
    expect(link.attributes('title')).toBe('https://huggingface.co/Contrastive-LM/CLM-v0.1-8B')
    expect(link.attributes('data-od-id')).toBe('research-source-1')
    expect(link.find('svg').exists()).toBe(true)

    expect(local.find('a').exists()).toBe(false)
    expect(local.get('.hp').attributes('title')).toBe('file:///C:/docs/model-card.md')
    expect(local.find('.help').exists()).toBe(false)

    expect(refused.find('a').exists()).toBe(false)
    expect(refused.get('.hp').attributes('title')).toBe('https://blog.example.com/rerankers-on-8gb')
  })

  it('says an unread or unsupported source is not evidence of absence', () => {
    const [read, unsupported, inaccessible] = rows([
      source({ number: 1 }),
      source({
        number: 2,
        read: false,
        outcome: 'retrieved',
        completeness: 'unsupported',
        relationship: null,
      }),
      source({
        number: 3,
        read: false,
        outcome: 'inaccessible',
        completeness: 'unsuccessful',
        relationship: null,
        retrieved_at: null,
      }),
    ])

    expect(read.find('.help').exists()).toBe(false)
    expect(unsupported.get('.s-st').text()).toBe('Unsupported format')
    expect(unsupported.get('.help').text()).toBe(NOTE)
    expect(unsupported.text()).not.toContain('today')
    expect(unsupported.find('a').exists()).toBe(false)
    expect(inaccessible.get('.help').text()).toBe(NOTE)
  })

  it('links reused evidence and says it was not freshly checked', () => {
    const [reused] = rows([source({ number: 1, reused: true })])

    expect(reused.find('a.hp').exists()).toBe(true)
    expect(reused.find('.s-st').exists()).toBe(false)
    expect(reused.text()).toContain('Saved earlier · read today 20:04 · not freshly checked')
  })
})

describe('ResearchReply citations', () => {
  const harnesses: { wrapper: VueWrapper; openCite: Ref<string | null> }[] = []

  function mountHarness(vm: ResearchViewVm): { wrapper: VueWrapper; openCite: Ref<string | null> } {
    const openCite = ref<string | null>(null)
    const wrapper = mount(
      defineComponent({
        setup: () => () =>
          h(ResearchReply, {
            view: vm,
            messageId: 4,
            now: () => NOW,
            openCite: openCite.value,
            jump: null,
            onCite: (key: string | null) => {
              openCite.value = key
            },
          }),
      }),
      { attachTo: document.body },
    )
    const harness = { wrapper, openCite }
    harnesses.push(harness)
    return harness
  }

  afterEach(() => {
    for (const harness of harnesses.splice(0)) {
      harness.wrapper.unmount()
    }
  })

  it('opens the passages a finding cites from that source, under the finding', async () => {
    const { wrapper, openCite } = mountHarness(reply())
    const button = wrapper.get('[data-od-id="citation-doc0-1"]')

    expect(button.attributes('aria-label')).toBe(
      'Citation 1: show the cited passage from huggingface.co/Contrastive-LM/CLM-v0.1-8B',
    )
    expect(button.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-od-id="citation-passage"]').exists()).toBe(false)

    await button.trigger('click')

    expect(openCite.value).toBe('doc0/1')
    const panel = wrapper.get('[data-od-id="citation-passage"]')
    expect(panel.element.parentElement).toBe(button.element.closest('li'))
    expect(panel.attributes('id')).toBe('cite-4')
    expect(panel.attributes('role')).toBe('group')
    expect(panel.attributes('aria-label')).toBe('Passage cited as [1]')
    expect(panel.findAll('blockquote').map((quote) => quote.text())).toEqual([
      'CLM-v0.1-8B is an 8.2B-parameter reranker.',
      'The model can be loaded in 4-bit with bitsandbytes.',
    ])
    expect(panel.text()).toContain('huggingface.co/Contrastive-LM/CLM-v0.1-8B')
    expect(panel.text()).toContain('Original source')
    expect(panel.text()).toContain('Read today 20:04')
    expect(button.attributes('aria-expanded')).toBe('true')
    expect(button.attributes('aria-controls')).toBe('cite-4')
    expect(wrapper.get('[data-od-id="citation-doc0-2"]').attributes('aria-expanded')).toBe('false')
    expect(wrapper.get('[data-od-id="citation-est0-3"]').attributes('aria-expanded')).toBe('false')
  })

  it('shows a passage as text, never as HTML', async () => {
    const { wrapper } = mountHarness(
      reply({
        sources: [
          source({
            passages: [{ passage_id: 'e1:p1', text: '<img src=x onerror="alert(1)"> `4-bit`' }],
          }),
        ],
        documented: [
          {
            claim: 'It loads in 4-bit.',
            assumptions: [],
            citations: [{ source_number: 1, passage_id: 'e1:p1' }],
          },
        ],
      }),
    )

    await wrapper.get('[data-od-id="citation-doc0-1"]').trigger('click')

    const quote = wrapper.get('[data-od-id="citation-passage"] blockquote')
    expect(quote.text()).toBe('<img src=x onerror="alert(1)"> 4-bit')
    expect(quote.find('img').exists()).toBe(false)
    expect(quote.get('code').text()).toBe('4-bit')
  })

  it('shows a passage with bold and paragraph breaks, not raw markers', async () => {
    const { wrapper } = mountHarness(
      reply({
        sources: [
          source({
            passages: [{ passage_id: 'e1:p1', text: '阿里 **ATH** 团队\n\n`HappyWan` 主打 **30 秒**' }],
          }),
        ],
        documented: [
          {
            claim: 'ATH ships it.',
            assumptions: [],
            citations: [{ source_number: 1, passage_id: 'e1:p1' }],
          },
        ],
      }),
    )

    await wrapper.get('[data-od-id="citation-doc0-1"]').trigger('click')

    const quote = wrapper.get('[data-od-id="citation-passage"] blockquote')
    const paragraphs = quote.findAll('p')
    expect(paragraphs.map((p) => p.text())).toEqual(['阿里 ATH 团队', 'HappyWan 主打 30 秒'])
    expect(quote.get('strong').text()).toBe('ATH')
    expect(quote.findAll('strong').map((s) => s.text())).toEqual(['ATH', '30 秒'])
    expect(quote.text()).not.toContain('**')
    expect(quote.text()).not.toContain('`')
  })

  it('pressing the same citation again closes it', async () => {
    const { wrapper, openCite } = mountHarness(reply())
    const button = wrapper.get('[data-od-id="citation-doc0-1"]')

    await button.trigger('click')
    await button.trigger('click')

    expect(openCite.value).toBeNull()
    expect(wrapper.find('[data-od-id="citation-passage"]').exists()).toBe(false)
    expect(button.attributes('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(button.element)
  })

  it('keeps one passage open at a time, with the source status and page link', async () => {
    const { wrapper, openCite } = mountHarness(reply())

    await wrapper.get('[data-od-id="citation-doc0-1"]').trigger('click')
    await wrapper.get('[data-od-id="citation-est0-3"]').trigger('click')

    expect(openCite.value).toBe('est0/3')
    expect(wrapper.findAll('[data-od-id="citation-passage"]')).toHaveLength(1)
    const panel = wrapper.get('[data-od-id="citation-passage"]')
    expect(panel.text()).toContain('Qwen3-8B, number of parameters: 8.2B.')
    expect(panel.text()).toContain('Original developer docs')
    expect(panel.text()).toContain('Read in part (truncated)')
    expect(panel.get('[data-od-id="citation-open-page"]').attributes('href')).toBe(
      'https://huggingface.co/Qwen/Qwen3-8B',
    )
  })

  it('offers no page link for a cited source that cannot be linked', async () => {
    const { wrapper } = mountHarness(
      reply({
        sources: [
          source({
            url: 'file:///C:/docs/model-card.md',
            passages: [{ passage_id: 'e1:p1', text: 'A local note.' }],
          }),
        ],
        documented: [
          {
            claim: 'It was noted locally.',
            assumptions: [],
            citations: [{ source_number: 1, passage_id: 'e1:p1' }],
          },
        ],
      }),
    )

    await wrapper.get('[data-od-id="citation-doc0-1"]').trigger('click')

    const panel = wrapper.get('[data-od-id="citation-passage"]')
    expect(panel.text()).toContain('/C:/docs/model-card.md')
    expect(panel.find('[data-od-id="citation-open-page"]').exists()).toBe(false)
  })

  it('the close button closes the passage and returns focus to its citation', async () => {
    const { wrapper, openCite } = mountHarness(reply())
    const button = wrapper.get('[data-od-id="citation-doc0-1"]')
    await button.trigger('click')

    const close = wrapper.get('[data-od-id="citation-close"]')
    expect(close.attributes('aria-label')).toBe('Close passage')
    const closeButton = close.element as HTMLElement
    closeButton.focus()
    await close.trigger('click')

    expect(openCite.value).toBeNull()
    expect(wrapper.find('[data-od-id="citation-passage"]').exists()).toBe(false)
    expect(document.activeElement).toBe(button.element)
  })

  it('Escape closes the passage, returns focus, and does not reach the shell', async () => {
    const onWindow = vi.fn()
    window.addEventListener('keydown', onWindow)
    const { wrapper, openCite } = mountHarness(reply())
    const button = wrapper.get('[data-od-id="citation-doc0-1"]')
    await button.trigger('click')
    const close = wrapper.get('[data-od-id="citation-close"]')
    const closeButton = close.element as HTMLElement
    closeButton.focus()

    await close.trigger('keydown', { key: 'Escape' })

    expect(openCite.value).toBeNull()
    expect(wrapper.find('[data-od-id="citation-passage"]').exists()).toBe(false)
    expect(document.activeElement).toBe(button.element)
    expect(onWindow).not.toHaveBeenCalled()

    await button.trigger('keydown', { key: 'Escape' })
    expect(onWindow).toHaveBeenCalledTimes(1)
    window.removeEventListener('keydown', onWindow)
  })
})

describe('ResearchReply footer and top line', () => {
  function mountFooter(vm: ResearchViewVm, jump: { messageId: number; question: string } | null = null) {
    return mount(ResearchReply, { props: { view: vm, messageId: 4, now: () => NOW, openCite: null, jump } })
  }

  const ENTRY = { digestId: 15, rank: 3, title: '#3', lang: 'en' }

  it('offers the continuation actions and the saved-evidence question, with helper text', async () => {
    const wrapper = mountFooter(reply())
    const foot = wrapper.get('.ra-foot')

    expect(foot.get('[data-od-id="research-stop-line"]').text()).toBe(
      'Stopped at the limit of 6 reads.',
    )
    expect(wrapper.findAll('[data-od-id="research-stop-line"]')).toHaveLength(1)
    const more = foot.get('[data-od-id="research-read-more"]')
    expect(more.text()).toBe('Read more sources')
    expect(more.attributes('aria-describedby')).toBe('mh-4')
    expect(foot.get('#mh-4').text()).toBe('Starts a new run with up to 6 more reads.')
    const reanswer = foot.get('[data-od-id="research-reanswer"]')
    expect(reanswer.text()).toBe('Re-answer from saved evidence')
    expect(reanswer.attributes('aria-describedby')).toBe('rh-4')
    expect(foot.get('#rh-4').text()).toBe('Nothing is fetched.')
    const ask = foot.get('[data-od-id="research-ask-saved"]')
    expect(ask.text()).toBe('Ask about saved evidence')

    await more.trigger('click')
    await reanswer.trigger('click')
    await ask.trigger('click')

    expect(wrapper.emitted('readMore')).toEqual([['req-research', ENTRY]])
    expect(wrapper.emitted('reanswer')).toEqual([['req-research', ENTRY]])
    expect(wrapper.emitted('askRecord')).toEqual([['req-research', ENTRY]])
  })

  it('a finished answer has no stop line and no continuation, but can still be asked about', () => {
    const wrapper = mountFooter(reply({ stop_reason: 'model_stop', continuation_available: false }))

    expect(wrapper.find('[data-od-id="research-stop-line"]').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="research-read-more"]').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="research-reanswer"]').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="research-ask-saved"]').exists()).toBe(true)
  })

  it('a saved reply says it is from saved evidence, with the evidence time and a jump link', async () => {
    const vm = reply(
      {
        kind: 'saved',
        continuation_available: false,
        evidence_at: new Date(2026, 9, 1, 20, 4).toISOString(),
      },
      { retrieves: false, requestKind: 'reanswer', continuesMessageId: 12 },
    )
    const wrapper = mountFooter(vm, { messageId: 12, question: 'Can it run?' })
    const top = wrapper.get('[data-od-id="saved-evidence-line"]')

    expect(top.text()).toContain('From saved evidence · not freshly checked')
    expect(top.text()).toContain('Continues the research above')
    expect(top.text()).toContain('Evidence read today 20:04')
    await top.get('[data-od-id="research-jump"]').trigger('click')
    expect(wrapper.emitted('jump')).toEqual([[12]])
    expect(wrapper.get('[data-od-id="research-ask-saved"]').text()).toBe('Ask about saved evidence')

    const plain = mountFooter(vm)
    expect(plain.find('[data-od-id="research-jump"]').exists()).toBe(false)
    expect(plain.get('[data-od-id="saved-evidence-line"]').text()).toContain(
      'Continues the research above',
    )
  })

  it('a saved question says which research it uses, and offers another question about it', async () => {
    const vm = reply(
      { kind: 'saved', continuation_available: false },
      { retrieves: false, requestKind: 'saved_question' },
    )
    const wrapper = mountFooter(vm, { messageId: 2, question: 'Can this run on my 8 GB GPU?' })
    const jump = wrapper.get('[data-od-id="research-jump"]')

    expect(jump.text()).toBe('Uses the research “Can this run on my 8 GB GPU?”')
    await jump.trigger('click')
    expect(wrapper.emitted('jump')).toEqual([[2]])
    expect(wrapper.get('[data-od-id="research-ask-saved"]').text()).toBe(
      'Ask another question about this research',
    )

    const plain = mountFooter(vm)
    expect(plain.find('[data-od-id="research-jump"]').exists()).toBe(false)
    expect(plain.get('[data-od-id="saved-evidence-line"]').text()).toContain('Uses earlier research')
  })

  it('a continuation that retrieved shows only its jump link, and a first research reply shows no top line', () => {
    const continued = mountFooter(reply({}, { requestKind: 'read_more', continuesMessageId: 9 }), {
      messageId: 9,
      question: 'Can it run?',
    })
    expect(continued.find('[data-od-id="saved-evidence-line"]').exists()).toBe(false)
    expect(continued.get('.ra-top [data-od-id="research-jump"]').text()).toBe(
      'Continues the research above',
    )

    expect(mountFooter(reply()).find('.ra-top').exists()).toBe(false)
  })

  it('leaves out the saved-evidence question when the entry is not known', async () => {
    const wrapper = mountFooter(reply({}, { ref: null }))

    expect(wrapper.find('[data-od-id="research-ask-saved"]').exists()).toBe(false)
    await wrapper.get('[data-od-id="research-read-more"]').trigger('click')
    expect(wrapper.emitted('readMore')).toEqual([['req-research', undefined]])
  })

  it('shows the footer in the entry language', () => {
    const wrapper = mountFooter(reply({}, { lang: 'zh-CN' }))

    expect(wrapper.get('[data-od-id="research-stop-line"]').text()).toBe(
      '已达到 6 次读取的上限，研究停止。',
    )
    expect(wrapper.get('[data-od-id="research-read-more"]').text()).toBe('读取更多来源')
    expect(wrapper.get('#mh-4').text()).toBe('开始新的研究，最多再读取 6 次。')
    expect(wrapper.get('[data-od-id="research-reanswer"]').text()).toBe('依据已存证据重新回答')
    expect(wrapper.get('#rh-4').text()).toBe('不会抓取任何内容。')
    expect(wrapper.get('[data-od-id="research-ask-saved"]').text()).toBe('就已存证据提问')
  })
})
