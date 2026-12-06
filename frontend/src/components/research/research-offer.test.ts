import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ResearchOffer from '@/components/research/ResearchOffer.vue'
import type { ResearchOfferVm } from '@/vm/session'

function offer(overrides: Partial<ResearchOfferVm> = {}): ResearchOfferVm {
  return {
    ref: { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' },
    question: 'Can it run?',
    active: true,
    lang: 'en',
    ...overrides,
  }
}

function mountOffer(value: ResearchOfferVm, answered = false) {
  return mount(ResearchOffer, { props: { offer: value, answered } })
}

describe('ResearchOffer', () => {
  it('offers research in the entry language and starts it on click', async () => {
    const wrapper = mountOffer(offer({ lang: 'zh-CN' }))
    const button = wrapper.get('button')

    expect(wrapper.get('.ra-offer p').text()).toBe('研究可以针对这个问题读取原始来源。')
    expect(button.text()).toContain('研究这个问题')
    expect(button.attributes('disabled')).toBeUndefined()

    await button.trigger('click')

    expect(wrapper.emitted('start')).toHaveLength(1)
  })

  it('disables the offer once it is no longer live', async () => {
    const stale = mountOffer(offer({ active: false }))

    expect(stale.get('button').attributes('disabled')).toBeDefined()

    await stale.get('button').trigger('click')

    expect(stale.emitted('start')).toBeUndefined()
  })

  it('disables the offer once a newer message follows it', async () => {
    const wrapper = mountOffer(offer(), true)

    expect(wrapper.get('button').attributes('disabled')).toBeDefined()
  })
})
