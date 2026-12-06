import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import HfTable from '@/components/thread/HfTable.vue'
import { hfEntry } from '@/components/thread/vm-builders'

const withVariant = hfEntry({
  key: 'hf:2',
  rank: 3,
  title: 'XingChen-AGI/TeleOCR',
  hf: {
    modelId: 'XingChen-AGI/TeleOCR',
    trending: '851',
    downloads30d: '31,584',
    likes: '1,129',
    pipeline: 'image-text-to-text',
    baseModel: 'Qwen/Qwen3-8B',
    variants: [
      {
        sourceId: 'Qwen/Qwen3-8B',
        title: 'Fine-tune of',
        url: 'https://huggingface.co/Qwen/Qwen3-8B',
      },
    ],
  },
})

const DIGEST_ID = 15

describe('HfTable', () => {
  it('anchors each row and its actions as the prototype does', () => {
    const wrapper = mount(HfTable, { props: { entries: [hfEntry()], digestId: DIGEST_ID } })

    expect(wrapper.get('tbody tr').attributes('data-od-id')).toBe('hf-row-2')
    expect(wrapper.find('[data-od-id="deepdive-hf-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="followup-hf-2"]').exists()).toBe(true)
  })

  it('names the nine comparison columns including Actions', () => {
    const wrapper = mount(HfTable, { props: { entries: [hfEntry()], digestId: DIGEST_ID } })
    const headers = wrapper.findAll('thead th').map((th) => th.text())

    expect(headers).toEqual([
      'Rank',
      'Model',
      'Link',
      'Trending',
      '30-day downloads',
      'Likes',
      'Pipeline',
      'Variants',
      'Actions',
    ])
  })

  it('renders one row per model with its metrics and pipeline', () => {
    const wrapper = mount(HfTable, { props: { entries: [hfEntry()], digestId: DIGEST_ID } })
    const row = wrapper.get('tbody tr')

    expect(row.text()).toContain('#2')
    expect(row.text()).toContain('Edge0/Audio8-ASR-Infinite')
    expect(row.text()).toContain('1,479')
    expect(row.text()).toContain('27,228')
    expect(row.text()).toContain('1,989')
    expect(row.text()).toContain('automatic-speech-recognition')
    expect(row.get('a.ext').attributes('href')).toBe('https://huggingface.co/Edge0/Audio8-ASR-Infinite')
    expect(row.get('a.ext').attributes('rel')).toBe('noopener')
  })

  it('shows a dash when no base model is declared', () => {
    const wrapper = mount(HfTable, { props: { entries: [hfEntry()], digestId: DIGEST_ID } })

    expect(wrapper.get('tbody tr').text()).toContain('—')
    expect(wrapper.get('tbody tr').text()).not.toContain('Fine-tune of')
  })

  it('shows the base model label and source id for a family variant', () => {
    const wrapper = mount(HfTable, { props: { entries: [withVariant], digestId: DIGEST_ID } })
    const row = wrapper.get('tbody tr')

    expect(row.text()).toContain('Fine-tune of')
    expect(row.text()).toContain('Qwen/Qwen3-8B')
  })

  it('keeps the table note about the dash', () => {
    const wrapper = mount(HfTable, { props: { entries: [hfEntry()], digestId: DIGEST_ID } })

    expect(wrapper.get('.table-note').text()).toContain('—')
  })
})

describe('HfTable research', () => {
  it('offers research only when the digest opts in', async () => {
    const entry = hfEntry()
    const plain = mount(HfTable, { props: { entries: [entry], digestId: DIGEST_ID } })
    expect(plain.find('[data-od-id="research-hf-2"]').exists()).toBe(false)

    const wrapper = mount(HfTable, {
      props: { entries: [entry], digestId: DIGEST_ID, research: true },
    })
    const research = wrapper.get('[data-od-id="research-hf-2"]')
    expect(research.attributes('aria-label')).toBe('Research: Edge0/Audio8-ASR-Infinite')
    await research.trigger('click')

    expect(wrapper.emitted('research')).toEqual([
      [
        {
          digestId: DIGEST_ID,
          rank: entry.rank,
          title: 'Edge0/Audio8-ASR-Infinite',
          lang: 'en',
        },
      ],
    ])
  })
})

describe('HfTable language', () => {
  it('uses Chinese headers and actions for zh-CN entries and keeps pipeline tags raw', () => {
    const wrapper = mount(HfTable, {
      props: {
        entries: [{ ...withVariant, lang: 'zh-CN' }, hfEntry({ lang: 'zh-CN' })],
        digestId: DIGEST_ID,
      },
    })

    const headers = wrapper.findAll('th').map((th) => th.text())
    expect(headers).toEqual(['排名', '模型', '链接', '热度', '30 天下载', '点赞', '任务类型', '变体', '操作'])
    expect(wrapper.get('[data-od-id="deepdive-hf-3"]').text()).toContain('深入了解')
    expect(wrapper.get('[data-od-id="followup-hf-3"]').text()).toContain('追问这条')
    expect(wrapper.text()).toContain('image-text-to-text')
    expect(wrapper.text()).not.toContain('Deep dive')
  })
})
