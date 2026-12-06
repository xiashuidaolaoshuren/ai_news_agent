import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ResearchClarify from '@/components/research/ResearchClarify.vue'
import type { ResearchClarificationVm } from '@/vm/session'

function clarify(
  overrides: Partial<ResearchClarificationVm> = {},
): ResearchClarificationVm {
  return {
    kind: 'story',
    choices: ['Alpha launches'],
    active: true,
    lang: 'en',
    ...overrides,
  }
}

function mountClarify(
  clarification: ResearchClarificationVm,
  nextUserText: string | null = null,
) {
  return mount(ResearchClarify, {
    props: { clarification, messageId: 8, nextUserText },
  })
}

describe('ResearchClarify', () => {
  it('asks which variant in the entry language, with the ids in mono', () => {
    const wrapper = mountClarify(
      clarify({
        kind: 'variant',
        choices: ['Org/Model-7B', 'Org/Model-14B'],
        lang: 'zh-CN',
      }),
    )

    expect(wrapper.get('section').attributes('lang')).toBe('zh-Hans')
    expect(wrapper.get('.clarify-lead').text()).toBe('要研究这条条目已保存的哪个变体？')
    expect(wrapper.findAll('.clarify li')).toHaveLength(2)
    expect(wrapper.findAll('.clarify .mono-c')).toHaveLength(2)
    expect(wrapper.get('.help').text()).toBe('在你选择之前不会抓取任何内容。')
  })

  it('shows a dozen long story titles and sends the exact one chosen', async () => {
    const choices = Array.from(
      { length: 12 },
      (_, index) => `Story ${index + 1}: a long headline that wraps at narrow widths`,
    )
    const wrapper = mountClarify(clarify({ choices }))
    const buttons = wrapper.findAll('.clarify button')

    expect(buttons).toHaveLength(12)
    expect(buttons[0]?.text()).toContain(choices[0])

    await buttons[2]?.trigger('click')

    expect(wrapper.emitted('choose')).toEqual([[choices[2]]])
  })

  it('disables the choices once the question is no longer live', async () => {
    const wrapper = mountClarify(clarify({ active: false }))
    const button = wrapper.get('.clarify button')

    expect(button.attributes('disabled')).toBeDefined()

    await button.trigger('click')

    expect(wrapper.emitted('choose')).toBeUndefined()
    expect(wrapper.find('.help').exists()).toBe(false)
  })

  it('marks the choice the next user message matched, ignoring case and spaces', () => {
    const wrapper = mountClarify(
      clarify({ kind: 'variant', choices: ['Org/Model-7B', 'Org/Model-14B'] }),
      '  org/model-7b ',
    )
    const buttons = wrapper.findAll('.clarify button')

    expect(buttons[0]?.attributes('aria-pressed')).toBe('true')
    expect(buttons[1]?.attributes('aria-pressed')).toBe('false')
    expect(buttons.every((button) => button.attributes('disabled') !== undefined)).toBe(true)
    expect(buttons[0]?.find('.ic').exists()).toBe(true)
  })
})
