import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import EntryRow from '@/components/thread/EntryRow.vue'
import { githubEntry, juyaEntry } from '@/components/thread/vm-builders'
import type { RefVm } from '@/vm/types'

const DIGEST_ID = 15

describe('EntryRow', () => {
  it('shows rank, title link, source tag, and host', () => {
    const wrapper = mount(EntryRow, { props: { entry: githubEntry(), digestId: DIGEST_ID } })

    expect(wrapper.get('.rank').text()).toBe('#1')
    expect(wrapper.get('h4 a').text()).toBe('NVIDIA/OpenShell')
    expect(wrapper.get('h4 a').attributes('href')).toBe('https://github.com/NVIDIA/OpenShell')
    expect(wrapper.get('h4 a').attributes('rel')).toBe('noopener')
    expect(wrapper.get('h4 a').attributes('target')).toBe('_blank')
    expect(wrapper.get('.src-tag').text()).toBe('GitHub')
    expect(wrapper.get('.entry-src').text()).toContain('Rust · 13,659 ★ · +2,503 today')
    expect(wrapper.get('.entry-src .ext').text()).toContain('github.com')
  })

  it('omits a null summary, reason, and caveat instead of labelling them empty', () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: githubEntry({ summary: null, whyItMatters: null, caveat: null }),
        digestId: DIGEST_ID,
      },
    })

    expect(wrapper.findAll('dt')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('Summary')
    expect(wrapper.text()).not.toContain('Why it matters')
  })

  it('labels the fields that are present', () => {
    const wrapper = mount(EntryRow, { props: { entry: githubEntry(), digestId: DIGEST_ID } })
    const labels = wrapper.findAll('dt').map((dt) => dt.text())

    expect(labels).toEqual(['Summary', 'Why it matters'])
  })

  it('marks a link as previewable only when the entry has a preview url', () => {
    const withPreview = mount(EntryRow, { props: { entry: githubEntry(), digestId: DIGEST_ID } })
    const withoutPreview = mount(EntryRow, {
      props: { entry: githubEntry({ previewUrl: null }), digestId: DIGEST_ID },
    })

    expect(withPreview.get('h4 a').attributes('data-preview')).toBe(
      'https://opengraph.test/openshell.png',
    )
    expect(withoutPreview.get('h4 a').attributes('data-preview')).toBeUndefined()
  })

  it('anchors the row and its actions as the prototype does', () => {
    const wrapper = mount(EntryRow, { props: { entry: githubEntry(), digestId: DIGEST_ID } })

    expect(wrapper.get('li').attributes('data-od-id')).toBe('entry-github-1')
    expect(wrapper.find('[data-od-id="deepdive-github-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="followup-github-1"]').exists()).toBe(true)
  })

  it('renders Deep dive and Ask about this actions', () => {
    const wrapper = mount(EntryRow, { props: { entry: githubEntry(), digestId: DIGEST_ID } })
    const footButtons = wrapper.findAll('.entry-foot .link-btn')

    expect(footButtons).toHaveLength(2)
    expect(footButtons[0]!.text()).toContain('Deep dive')
    expect(footButtons[1]!.text()).toContain('Ask about this')
  })

  it('offers research only when the digest opts in', async () => {
    const entry = githubEntry()
    const plain = mount(EntryRow, { props: { entry, digestId: DIGEST_ID } })
    expect(plain.find('[data-od-id="research-github-1"]').exists()).toBe(false)

    const wrapper = mount(EntryRow, {
      props: { entry, digestId: DIGEST_ID, research: true },
    })
    const research = wrapper.get('[data-od-id="research-github-1"]')
    expect(research.classes()).toContain('link-btn')
    expect(research.text()).toContain('Research')
    await research.trigger('click')

    expect(wrapper.emitted('research')).toEqual([
      [{ digestId: DIGEST_ID, rank: entry.rank, title: entry.title, lang: 'en' }],
    ])
    expect(wrapper.emitted('ask')).toBeUndefined()
  })

  it('renders blank-line-separated Juya prose as separate paragraphs', () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: juyaEntry({ summary: 'First sentence.\n\nSecond paragraph.' }),
        digestId: DIGEST_ID,
      },
    })

    const paragraphs = wrapper.findAll('.entry-body dd')[0]?.findAll('p') ?? []
    expect(paragraphs.map((paragraph) => paragraph.text())).toEqual([
      'First sentence.',
      'Second paragraph.',
    ])
  })

  it('keeps a single Juya paragraph as one paragraph', () => {
    const wrapper = mount(EntryRow, { props: { entry: juyaEntry(), digestId: DIGEST_ID } })

    const paragraphs = wrapper.findAll('.entry-body dd')[0]?.findAll('p') ?? []
    expect(paragraphs.map((paragraph) => paragraph.text())).toEqual([
      'Google released Gemini 4 Argon.',
    ])
  })

  it('never renders Juya prose as markup', () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: juyaEntry({ summary: '<script>alert(1)</script> & more' }),
        digestId: DIGEST_ID,
      },
    })

    expect(wrapper.find('.entry-body script').exists()).toBe(false)
    expect(wrapper.get('.entry-body dd').text()).toContain('<script>alert(1)</script> & more')
  })

  it('labels Juya fields in Chinese and collapses long details', () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: juyaEntry({
          summary: '第一段。'.repeat(40),
          whyItMatters: '影响。'.repeat(30),
          juya: {
            topic: '要闻',
            originalUrl: null,
            storyNumber: 1,
            background: '背景段落一。\n\n背景段落二。',
          },
        }),
        digestId: DIGEST_ID,
      },
    })

    expect(wrapper.findAll('dt').map((dt) => dt.text())).toEqual(['摘要', '为什么重要'])
    const toggle = wrapper.get('.entry-toggle')
    expect(toggle.text()).toBe('展开详情')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.text()).not.toContain('背景段落一')
  })

  it('expands full text and background with an accessible state', async () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: juyaEntry({
          summary: '摘要。'.repeat(80),
          juya: {
            topic: '要闻',
            originalUrl: null,
            storyNumber: 1,
            background: '背景段落一。\n\n背景段落二。',
          },
        }),
        digestId: DIGEST_ID,
      },
    })

    const toggle = wrapper.get('.entry-toggle')
    await toggle.trigger('click')

    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(toggle.text()).toBe('收起详情')
    expect(wrapper.findAll('dt').map((dt) => dt.text())).toContain('背景知识')
    expect(wrapper.text()).toContain('背景段落一。')
    expect(wrapper.text()).toContain('背景段落二。')
  })

  it('omits the Juya disclosure when there is nothing more to show', () => {
    const wrapper = mount(EntryRow, {
      props: {
        entry: juyaEntry({
          summary: 'Short summary.',
          whyItMatters: 'Short reason.',
          juya: { topic: '要闻', originalUrl: null, storyNumber: 1, background: null },
        }),
        digestId: DIGEST_ID,
      },
    })

    expect(wrapper.find('.entry-toggle').exists()).toBe(false)
  })

  it('emits ask with a RefVm for a Juya story', async () => {
    const title = '有关部门拟增列AI技术'
    const entry = juyaEntry({ title, lang: 'en' })
    const expected: RefVm = { digestId: DIGEST_ID, rank: entry.rank, title, lang: 'en' }
    const wrapper = mount(EntryRow, {
      props: { entry, digestId: DIGEST_ID },
    })

    const askBtn = wrapper
      .findAll('.entry-foot .link-btn')
      .find((b) => b.text().includes('Ask about this'))
    await askBtn!.trigger('click')

    expect(wrapper.emitted('ask')).toEqual([[expected]])
  })

  it('emits ask with a RefVm for a GitHub entry', async () => {
    const entry = githubEntry()
    const expected: RefVm = { digestId: DIGEST_ID, rank: entry.rank, title: entry.title, lang: 'en' }
    const wrapper = mount(EntryRow, { props: { entry, digestId: DIGEST_ID } })

    const askBtn = wrapper
      .findAll('.entry-foot .link-btn')
      .find((b) => b.text().includes('Ask about this'))
    await askBtn!.trigger('click')

    expect(wrapper.emitted('ask')).toEqual([[expected]])
  })
})


describe('EntryRow language', () => {
  it('shows Chinese chrome for a zh-CN entry', () => {
    const wrapper = mount(EntryRow, {
      props: { entry: githubEntry({ lang: 'zh-CN' }), digestId: DIGEST_ID },
    })

    const labels = wrapper.findAll('dt').map((dt) => dt.text())
    expect(labels).toContain('摘要')
    expect(labels).toContain('为什么重要')
    expect(wrapper.get('[data-od-id="deepdive-github-1"]').text()).toContain('深入了解')
    expect(wrapper.get('[data-od-id="followup-github-1"]').text()).toContain('追问这条')
    expect(wrapper.text()).not.toContain('Deep dive')
  })

  it('shows English chrome for an en Juya entry', () => {
    const wrapper = mount(EntryRow, {
      props: { entry: juyaEntry({ lang: 'en' }), digestId: DIGEST_ID },
    })

    const labels = wrapper.findAll('dt').map((dt) => dt.text())
    expect(labels).toContain('Summary')
    expect(wrapper.text()).not.toContain('摘要')
    expect(wrapper.get('[data-od-id="deepdive-juya-3"]').text()).toContain('Deep dive')
  })
})

describe('EntryRow source label', () => {
  it('shows the source once when the entry has no metadata', () => {
    const wrapper = mount(EntryRow, {
      props: { entry: githubEntry({ meta: undefined, sourceName: 'GitHub' }), digestId: DIGEST_ID },
    })

    const src = wrapper.get('.entry-src')
    expect(src.findAll('.src-tag')).toHaveLength(1)
    expect(src.text().match(/GitHub/g)).toHaveLength(1)
  })

  it('keeps a publisher name that differs from the source tag', () => {
    const wrapper = mount(EntryRow, {
      props: { entry: githubEntry({ meta: undefined, sourceName: 'NVIDIA' }), digestId: DIGEST_ID },
    })

    expect(wrapper.get('.entry-src').text()).toContain('NVIDIA')
  })
})
