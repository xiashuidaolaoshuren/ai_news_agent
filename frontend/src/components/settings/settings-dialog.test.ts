import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SettingsDialog, { type SettingsDialogVm } from '@/components/settings/SettingsDialog.vue'
import { createScheduleController, type ScheduleDeps } from '@/stores/schedule'
import type { KeysVm, SourceProfileVm } from '@/vm/settings'

// The Schedule tab reads the store the app uses; only its server deps are fake.
const hoisted = vi.hoisted(() => ({ store: null as unknown }))

vi.mock('@/stores/schedule', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/stores/schedule')>()
  return { ...actual, useScheduleStore: () => hoisted.store }
})

function scheduleDeps() {
  return {
    getStatus: async () => ({
      can_manage: true,
      enabled: true,
      time: '08:00',
      timezone: 'Asia/Shanghai',
      next_due_at: null,
      last_checked_at: null,
      check_stale: false,
      last_run: null,
      last_delivery: null,
      channels: [],
    }),
    listRecords: async () => [],
    getSchedule: async () => ({
      enabled: true,
      time: '08:00',
      timezone: 'Asia/Shanghai',
      sources: ['juya'],
      topic: null,
    }),
    listChannels: async () => ({ secret_key_configured: true, secrets: {}, channels: [] }),
    previewSchedule: async () => ({ next_due_at: null, owed_date: null }),
  }
}

beforeEach(() => {
  hoisted.store = createScheduleController(scheduleDeps() as unknown as ScheduleDeps)
})

const KEYS: KeysVm = {
  readOnly: false,
  llmUnreadable: false,
  llmConfig: {
    state: 'active',
    model: { value: 'env-model', source: 'environment' },
    baseUrl: { value: 'https://env.example/v1', source: 'environment' },
  },
  draft: {
    llmKey: '',
    llmUrl: '',
    llmModel: '',
    github: '',
    hf: '',
    zhihu: '',
    bilibiliSessdata: '',
    bilibiliBiliJct: '',
    bilibiliBuvid3: '',
  },
  rows: {},
  messages: {},
  results: {},
  testing: null,
  githubAuthError: false,
}

const PROFILES: SourceProfileVm[] = [
  { name: 'juya', hidden: false, itemCount: 5 },
  {
    name: 'github',
    hidden: false,
    itemCount: 5,
    keywords: [],
    minStars: 0,
    language: null,
  },
  { name: 'huggingface', hidden: false, itemCount: 5, pipelineTag: null },
  { name: 'openrouter', hidden: false, itemCount: 5, freeOnly: false },
  { name: 'zhihu', hidden: false, itemCount: 5 },
  { name: 'bilibili', hidden: true },
]

/** Attached dialogs share one document, so each test releases its own. */
const mounted: { unmount(): void }[] = []

afterEach(() => {
  for (const wrapper of mounted.splice(0)) {
    wrapper.unmount()
  }
})

function dialogVm(overrides: Partial<SettingsDialogVm> = {}): SettingsDialogVm {
  return {
    open: true,
    tab: 'sources',
    language: 'source_default',
    profiles: PROFILES,
    fieldErrors: {},
    saved: false,
    loadError: null,
    focus: null,
    keys: { ...KEYS },
    ...overrides,
  }
}

function mountDialog(
  overrides: Partial<{
    tab: 'sources' | 'keys' | 'schedule'
    focus: string | null
    githubAuthError: boolean
  }> = {},
) {
  const wrapper = mount(SettingsDialog, {
    attachTo: document.body,
    props: {
      vm: {
        open: true,
        tab: overrides.tab ?? 'sources',
        language: 'source_default',
        profiles: PROFILES,
        fieldErrors: {},
        saved: false,
        loadError: null,
        focus: overrides.focus ?? null,
        keys: { ...KEYS, githubAuthError: overrides.githubAuthError ?? false },
      },
    },
  })
  mounted.push(wrapper)
  return wrapper
}

describe('SettingsDialog', () => {
  it('returns focus to whatever opened it when it closes', async () => {
    const opener = document.createElement('button')
    opener.id = 'settings-btn'
    document.body.append(opener)
    opener.focus()

    const wrapper = mount(SettingsDialog, {
      attachTo: document.body,
      props: { vm: { ...dialogVm(), open: true } },
    })
    mounted.push(wrapper)
    await flushPromises()

    await wrapper.setProps({ vm: { ...dialogVm(), open: false } })
    await flushPromises()

    expect(document.activeElement).toBe(opener)
    opener.remove()
  })

  it('switches tabs with the arrow keys', async () => {
    const wrapper = mountDialog()

    const sources = wrapper.get('[data-od-id="settings-tab-sources"]')
    sources.element.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    )
    await flushPromises()

    expect(wrapper.emitted('setTab')).toEqual([['keys']])
  })

  it('closes on Escape from inside the dialog', async () => {
    const wrapper = mountDialog()

    wrapper.get('[data-od-id="settings-dialog"]').element.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
    )
    await flushPromises()

    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('lists every source on the Sources tab, including a hidden one', () => {
    const wrapper = mountDialog()

    expect(wrapper.get('[data-od-id="settings-dialog"]').attributes('role')).toBe('dialog')
    expect(wrapper.get('[data-od-id="settings-tab-sources"]').attributes('aria-selected')).toBe(
      'true',
    )
    for (const name of ['juya', 'github', 'huggingface', 'openrouter', 'zhihu', 'bilibili']) {
      expect(wrapper.find(`[data-od-id="settings-source-${name}"]`).exists()).toBe(true)
    }
    expect(wrapper.find('[data-od-id="settings-output-language"]').exists()).toBe(true)
  })

  it('asks to save the current sources', async () => {
    const wrapper = mountDialog()

    await wrapper.get('[data-od-id="save-sources"]').trigger('click')

    expect(wrapper.emitted('save')).toHaveLength(1)
  })

  it('asks for the Keys tab and renders its panel there', async () => {
    const sources = mountDialog()
    await sources.get('[data-od-id="settings-tab-keys"]').trigger('click')
    expect(sources.emitted('setTab')).toEqual([['keys']])

    const keys = mountDialog({ tab: 'keys' })
    expect(keys.get('[data-od-id="settings-tab-keys"]').attributes('aria-selected')).toBe('true')
    expect(keys.find('[data-od-id="keys-llm-group"]').exists()).toBe(true)
    expect(keys.text()).toContain('Secrets are never shown after saving.')
    expect(keys.find('[data-od-id="save-sources"]').exists()).toBe(false)
  })

  it('scrolls to, flashes and focuses the source a gear asked for', async () => {
    const wrapper = mountDialog({ focus: 'github' })
    await flushPromises()

    const section = wrapper.get('#set-github')
    expect(section.classes()).toContain('hl')
    expect((document.activeElement as HTMLElement | null)?.tagName).toBe('INPUT')
    expect(section.get('input').element).toBe(document.activeElement)
    expect(wrapper.emitted('focusDone')).toHaveLength(1)

    wrapper.unmount()
  })

  it('focuses the key row a Keys jump asked for', async () => {
    const wrapper = mountDialog({ tab: 'keys', focus: 'github' })
    await flushPromises()

    expect(wrapper.get('[data-od-id="key-row-github"]').classes()).toContain('hl')
    expect((document.activeElement as HTMLElement | null)?.id).toBe('key-github')
    expect(wrapper.emitted('focusDone')).toHaveLength(1)

    wrapper.unmount()
  })

  it('jumps from the GitHub auth warning to the Keys row', async () => {
    const wrapper = mountDialog({ githubAuthError: true })
    await flushPromises()

    const warning = wrapper.get('[data-od-id="github-auth-warning"]')
    await warning.get('button').trigger('click')

    expect(wrapper.emitted('gotoKeys')).toHaveLength(1)
  })

  it('puts focus on the open tab when no section is asked for', async () => {
    const wrapper = mountDialog()
    await flushPromises()

    expect(document.activeElement?.id).toBe('tab-sources')
    expect(wrapper.emitted('focusDone')).toBeUndefined()

    wrapper.unmount()
  })

  it('moves through Sources, Keys and Schedule with the arrow keys, wrapping at both ends', async () => {
    const fromKeys = mountDialog({ tab: 'keys' })
    fromKeys
      .get('[data-od-id="settings-tab-keys"]')
      .element.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
    await flushPromises()
    expect(fromKeys.emitted('setTab')).toEqual([['schedule']])

    const fromSchedule = mountDialog({ tab: 'schedule' })
    fromSchedule
      .get('[data-od-id="settings-tab-schedule"]')
      .element.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
    await flushPromises()
    expect(fromSchedule.emitted('setTab')).toEqual([['sources']])

    const fromSources = mountDialog()
    fromSources
      .get('[data-od-id="settings-tab-sources"]')
      .element.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
    await flushPromises()
    expect(fromSources.emitted('setTab')).toEqual([['schedule']])
  })

  it('asks for the Schedule tab from the tab list', async () => {
    const wrapper = mountDialog()

    await wrapper.get('[data-od-id="settings-tab-schedule"]').trigger('click')

    expect(wrapper.emitted('setTab')).toEqual([['schedule']])
  })

  it('renders the Schedule panel on its tab with the Keys-style footer', async () => {
    const wrapper = mountDialog({ tab: 'schedule' })
    await flushPromises()

    expect(wrapper.get('[data-od-id="settings-tab-schedule"]').attributes('aria-selected')).toBe(
      'true',
    )
    expect(wrapper.find('[data-od-id="settings-schedule"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Secrets are never shown after saving.')
    expect(wrapper.find('[data-od-id="save-sources"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('passes the Juya all state to the Schedule panel as the 20-story cap', async () => {
    const all = mount(SettingsDialog, {
      attachTo: document.body,
      props: {
        vm: dialogVm({ tab: 'schedule', profiles: [{ name: 'juya', hidden: false, itemCount: 'all' }] }),
      },
    })
    mounted.push(all)
    await flushPromises()
    expect(all.find('[data-od-id="schedule-juya-cap"]').exists()).toBe(true)
    all.unmount()

    const counted = mount(SettingsDialog, {
      attachTo: document.body,
      props: {
        vm: dialogVm({ tab: 'schedule', profiles: [{ name: 'juya', hidden: false, itemCount: 5 }] }),
      },
    })
    mounted.push(counted)
    await flushPromises()
    expect(counted.find('[data-od-id="schedule-juya-cap"]').exists()).toBe(false)
    counted.unmount()
  })
})

describe('SettingsDialog tab scroll', () => {
  it('opens each tab at its top, not where the last one was left', async () => {
    const wrapper = mountDialog({ tab: 'sources' })
    const body = document.querySelector<HTMLElement>('.modal-body')!
    body.scrollTop = 120

    await wrapper.setProps({ vm: dialogVm({ tab: 'keys' }) })

    expect(body.scrollTop).toBe(0)
  })
})
