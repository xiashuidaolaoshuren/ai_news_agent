import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { HistorySearchResultOut } from '@/api/generated/types.gen'
import HistoryPanel from '@/components/history/HistoryPanel.vue'
import { githubEntry } from '@/components/thread/vm-builders'
import {
  EMPTY_HISTORY_FILTERS,
  toHistoryMatchVm,
  toHistoryPanelVm,
  type HistoryPanelVm,
} from '@/vm'
import type { RefVm } from '@/vm/types'

const MATCH = {
  ref: { token: 'd15r3', digest_id: 15, run_id: 4, entry_id: 3, rank: 3 },
  generated_at: '2026-10-01T20:04:00',
  source_kind: 'github' as const,
  title: 'NVIDIA/OpenShell',
  url: 'https://github.com/NVIDIA/OpenShell',
  excerpt: 'OpenShell is the safe, private runtime for autonomous AI agents.',
  score: 9,
  topics: ['Agent tooling'],
  session_id: 's1',
}

const RESULT: HistorySearchResultOut = {
  matches: [MATCH],
  caveats: [],
  archive_truncated: false,
  scanned_count: 1,
}

/** An opened result with one match, resolved to an entry or falling back to markdown. */
function openedVm(
  options: { url?: string | null; withEntry?: boolean; sessionId?: string | null } = {},
): HistoryPanelVm {
  const match = toHistoryMatchVm({
    ...MATCH,
    session_id: options.sessionId === undefined ? MATCH.session_id : options.sessionId,
    url: options.url === undefined ? MATCH.url : (options.url as string),
  })
  return toHistoryPanelVm({
    filters: { ...EMPTY_HISTORY_FILTERS, text: 'openshell' },
    status: 'ready',
    result: RESULT,
    error: null,
    opened: {
      match,
      status: 'ready',
      item: {
        token: match.token,
        entry: options.withEntry === true ? githubEntry() : null,
        markdown: 'A saved reply.',
      },
      error: null,
    },
    catalog: [
      { name: 'juya', label: 'Juya' },
      { name: 'github', label: 'GitHub' },
    ],
  })
}

function opened(wrapper: ReturnType<typeof mount>) {
  return wrapper.get('[data-od-id="history-opened-result"]')
}

function mountOpened(
  options: { url?: string | null; withEntry?: boolean; sessionId?: string | null } = {},
  currentSessionId: string | null = 's1',
) {
  return mount(HistoryPanel, {
    props: { vm: openedVm(options), currentSessionId },
  })
}

describe('HistoryPanel opened result', () => {
  it('shows the topic and offers the source page and Ask in chat', async () => {
    const wrapper = mountOpened()
    const block = opened(wrapper)

    expect(block.text()).toContain('Agent tooling')

    const link = block.get('a.btn')
    expect(link.attributes('href')).toBe('https://github.com/NVIDIA/OpenShell')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toContain('noopener')
    expect(link.text()).toContain('Open source page')

    const ask = block.findAll('button').find((button) => button.text().includes('Ask in chat'))
    expect(ask).toBeDefined()

    await ask?.trigger('click')

    const expected: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    expect(wrapper.emitted('ask')).toEqual([[expected]])
  })

  it('keeps the actions when the saved entry resolved', () => {
    const wrapper = mountOpened({ withEntry: true })
    const block = opened(wrapper)

    expect(block.find('.entries').exists()).toBe(true)
    expect(block.get('a.btn').text()).toContain('Open source page')
    expect(block.text()).toContain('Ask in chat')
    expect(block.find('[data-od-id^="research-"]').exists()).toBe(false)
  })

  it('leaves the source page out when the match has no usable url', () => {
    const wrapper = mountOpened({ url: 'javascript:alert(1)' })
    const block = opened(wrapper)

    expect(block.find('a.btn').exists()).toBe(false)
    expect(block.text()).toContain('Ask in chat')
  })

  it('hides the chat actions when the digest belongs to another conversation', () => {
    for (const sessionId of [null, 's2']) {
      const wrapper = mountOpened({ withEntry: true, sessionId })
      const block = opened(wrapper)

      expect(block.text()).not.toContain('Ask in chat')
      expect(block.text()).not.toContain('Deep dive')
      expect(block.text()).toContain('Open source page')
    }
  })
})

describe('HistoryPanel scheduled results', () => {
  function scheduledVm(chat: {
    chatId: string | null
    title?: string | null
    pending?: boolean
    error?: string | null
  }): HistoryPanelVm {
    const vm = openedVm()
    const match = {
      ...vm.opened!.match,
      sessionId: null,
      scheduled: true,
      scheduledChatId: chat.chatId,
    }
    return {
      ...vm,
      matches: [match],
      opened: {
        ...vm.opened!,
        match,
        chat: { title: null, pending: false, error: null, ...chat },
      },
    }
  }

  const tags = '[data-od-id="history-scheduled-tag"]'
  const start = '[data-od-id="history-start-chat"]'
  const next = '[data-od-id="history-continue-chat"]'

  it('tags the result row and the opened result', () => {
    const wrapper = mount(HistoryPanel, { props: { vm: scheduledVm({ chatId: null }) } })

    expect(wrapper.findAll(tags)).toHaveLength(2)
    expect(wrapper.get(tags).text()).toBe('Scheduled')
  })

  it('does not tag or offer a chat for an ordinary result', () => {
    const wrapper = mountOpened()

    expect(wrapper.find(tags).exists()).toBe(false)
    expect(wrapper.find(start).exists()).toBe(false)
    expect(wrapper.find(next).exists()).toBe(false)
  })

  it('offers Start chat until a chat exists', async () => {
    const vm = scheduledVm({ chatId: null })
    const wrapper = mount(HistoryPanel, { props: { vm } })

    expect(wrapper.find(next).exists()).toBe(false)
    await wrapper.get(start).trigger('click')

    expect(wrapper.emitted('startChat')).toEqual([[vm.opened!.match]])
  })

  it('offers Continue chat once a chat exists, naming the conversation', async () => {
    const vm = scheduledVm({ chatId: 'chat-1', title: 'Scheduled digest for 2026-09-16' })
    const wrapper = mount(HistoryPanel, { props: { vm } })

    expect(wrapper.find(start).exists()).toBe(false)
    expect(wrapper.text()).toContain('Opens \u201cScheduled digest for 2026-09-16\u201d')
    await wrapper.get(next).trigger('click')

    expect(wrapper.emitted('continueChat')).toEqual([[vm.opened!.match]])
  })

  it('disables the button while pending and shows the error', () => {
    const wrapper = mount(HistoryPanel, {
      props: { vm: scheduledVm({ chatId: null, pending: true, error: 'That chat was deleted.' }) },
    })

    expect(wrapper.get(start).attributes('disabled')).toBeDefined()
    expect(wrapper.get('[role="alert"]').text()).toBe('That chat was deleted.')
  })

  it('offers the entry actions in the scheduled digest\u2019s own chat', () => {
    const wrapper = mount(HistoryPanel, {
      props: { vm: scheduledVm({ chatId: 's9' }), currentSessionId: 's9' },
    })

    expect(opened(wrapper).text()).toContain('Ask in chat')
  })
})
