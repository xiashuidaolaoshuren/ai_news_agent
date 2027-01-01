import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SchedulePanel from '@/components/settings/SchedulePanel.vue'
import {
  createScheduleController,
  ScheduleRequestError,
  type ScheduleDeps,
} from '@/stores/schedule'

// The panel reads the store the app uses; the controller is real and only its server deps are fake.
const hoisted = vi.hoisted(() => ({ store: null as unknown }))

vi.mock('@/stores/schedule', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/stores/schedule')>()
  return { ...actual, useScheduleStore: () => hoisted.store }
})

const SCHEDULE = {
  enabled: true,
  time: '08:00',
  timezone: 'Asia/Shanghai',
  sources: ['juya'],
  topic: null,
}

const CHANNELS = [
  {
    channel: 'email',
    state: 'active',
    enabled: true,
    confirmed_at: '2026-12-20T09:00:00Z',
    reason: null,
    settings: {
      host: 'smtp.example.com',
      port: 465,
      tls_mode: 'implicit',
      username: 'digest-login',
      sender: 'digest@example.com',
      recipient: 'owner@example.com',
    },
    pending_test_id: null,
  },
  {
    channel: 'wecom',
    state: 'needs_test',
    enabled: false,
    confirmed_at: null,
    reason: null,
    settings: {},
    pending_test_id: null,
  },
  {
    channel: 'whatsapp',
    state: 'not_ready',
    enabled: false,
    confirmed_at: null,
    reason: 'Add an approved template ID.',
    settings: { sender: '+15550199', destination: '+15550100', template_id: '' },
    pending_test_id: null,
  },
]

const SECRETS = {
  SMTP_PASSWORD: 'set',
  WECOM_WEBHOOK_URL: 'unset',
  TWILIO_ACCOUNT_SID: 'unset',
  TWILIO_AUTH_TOKEN: 'unset',
}

function status(overrides: Record<string, unknown> = {}) {
  return {
    can_manage: true,
    enabled: true,
    time: '08:00',
    timezone: 'Asia/Shanghai',
    next_due_at: '2026-12-29T08:00:00+08:00',
    last_checked_at: '2026-12-28T08:30:00+08:00',
    check_stale: false,
    last_run: null,
    last_delivery: null,
    channels: CHANNELS.map(({ channel, state, enabled, confirmed_at, reason }) => ({
      channel,
      state,
      enabled,
      confirmed_at,
      reason,
    })),
    ...overrides,
  }
}

function list(overrides: { channels?: unknown[]; secrets?: Record<string, string>; secretKey?: boolean } = {}) {
  return {
    secret_key_configured: overrides.secretKey ?? true,
    secrets: overrides.secrets ?? SECRETS,
    channels: overrides.channels ?? CHANNELS,
  }
}

const RECORDS = [
  {
    id: 1,
    kind: 'scheduled',
    date: '2026-12-28',
    channel: 'email',
    status: 'accepted',
    attempts: 1,
    created_at: '2026-12-28T08:01:00+08:00',
    updated_at: '2026-12-28T08:01:05+08:00',
    last_attempt_at: '2026-12-28T08:01:05+08:00',
    next_attempt_at: null,
    error: null,
  },
  {
    id: 2,
    kind: 'test',
    date: null,
    channel: 'email',
    status: 'accepted',
    attempts: 1,
    created_at: '2026-12-27T13:02:00+08:00',
    updated_at: '2026-12-27T13:02:05+08:00',
    last_attempt_at: '2026-12-27T13:02:05+08:00',
    next_attempt_at: null,
    error: null,
  },
]

interface View {
  status?: Record<string, unknown>
  list?: ReturnType<typeof list> | null
  records?: unknown[]
}

/** Channel rows are typed loosely here: each test overrides one field of a real row. */

function makeDeps(view: View = {}) {
  const current = view.status ?? status()
  return {
    getStatus: vi.fn(async () => current),
    listRecords: vi.fn(async () => view.records ?? RECORDS),
    getSchedule: vi.fn(async () => SCHEDULE),
    saveSchedule: vi.fn(async (body: Record<string, unknown>) => ({ ...SCHEDULE, ...body })),
    previewSchedule: vi.fn(
      async (body: { time: string }): Promise<{ next_due_at: string | null; owed_date: string | null }> => ({
        next_due_at: `2026-12-29T${body.time}:00+08:00`,
        owed_date: null,
      }),
    ),
    listChannels: vi.fn(async () => (view.list === undefined ? list() : view.list)),
    saveChannel: vi.fn(async (channel: string) => CHANNELS.find((row) => row.channel === channel)),
    setChannelEnabled: vi.fn(async (channel: string) => ({
      ...CHANNELS.find((row) => row.channel === channel),
      enabled: true,
    })),
    deleteSecret: vi.fn(async () => {}),
    testChannel: vi.fn(async (channel: string) => ({
      channel,
      status: 'accepted',
      error: null,
      test_id: 7,
    })),
    confirmChannel: vi.fn(async (channel: string) => CHANNELS.find((row) => row.channel === channel)),
    dryRun: vi.fn(async () => ({
      due: false,
      reason: 'not_due',
      action: 'none',
      next_due_at: '2026-12-29T08:00:00+08:00',
    })),
    setupScript: vi.fn(async () => ({
      script: '# AI News Research Agent: daily digest check',
      filename: 'setup-scheduled-digest.ps1',
    })),
  }
}

type Deps = ReturnType<typeof makeDeps>

const mounted: { unmount(): void }[] = []

afterEach(() => {
  for (const wrapper of mounted.splice(0)) {
    wrapper.unmount()
  }
  document.body.innerHTML = ''
})

async function mountPanel(juyaAll = false, view: View = {}) {
  const deps = makeDeps(view)
  hoisted.store = createScheduleController(deps as unknown as ScheduleDeps)
  const wrapper = mount(SchedulePanel, { props: { juyaAll }, attachTo: document.body })
  mounted.push(wrapper)
  await flushPromises()
  return { wrapper, deps: deps as Deps }
}

function text(wrapper: { get(selector: string): { text(): string } }, id: string): string {
  return wrapper.get(`[data-od-id="${id}"]`).text()
}

beforeEach(() => {
  hoisted.store = null
})

describe('SchedulePanel loading and next due', () => {
  it('loads the schedule on mount and fills the form from the saved values', async () => {
    const { wrapper, deps } = await mountPanel()

    expect(deps.getStatus).toHaveBeenCalled()
    expect(deps.getSchedule).toHaveBeenCalled()
    expect((wrapper.get('[data-od-id="schedule-time"]').element as HTMLInputElement).value).toBe(
      '08:00',
    )
    expect(wrapper.get('[data-od-id="schedule-timezone"]').element.tagName).toBe('SELECT')
    const zones = wrapper
      .findAll('[data-od-id="schedule-timezone"] option')
      .map((option) => option.attributes('value') ?? option.text())
    expect(zones).toContain('Asia/Shanghai')
    expect(zones).toContain('UTC')
    wrapper.unmount()
  })

  it('shows the next due time of the unsaved form before saving', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-time"]').setValue('09:30')
    await flushPromises()

    expect(deps.previewSchedule).toHaveBeenLastCalledWith(
      expect.objectContaining({ time: '09:30', timezone: 'Asia/Shanghai' }),
    )
    expect(text(wrapper, 'schedule-next-due')).toContain('09:30')
    expect(text(wrapper, 'schedule-next-due')).toContain('Asia/Shanghai')
    expect(deps.saveSchedule).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('says the schedule is off without a next time when it is disabled', async () => {
    const { wrapper } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-enabled"]').trigger('click')

    expect(text(wrapper, 'schedule-next-due')).toContain(
      'Scheduled digests are off. Nothing will be collected or sent.',
    )
    expect(wrapper.get('[data-od-id="schedule-enabled"]').attributes('aria-checked')).toBe('false')
    wrapper.unmount()
  })

  it('says a date already due is still caught up after saving', async () => {
    const { wrapper, deps } = await mountPanel()
    deps.previewSchedule.mockResolvedValue({ next_due_at: '2026-12-29T07:00:00+08:00', owed_date: '2026-12-28' })

    await wrapper.get('[data-od-id="schedule-time"]').setValue('07:00')
    await flushPromises()

    expect(text(wrapper, 'schedule-next-due')).toContain(
      'The 2026-12-28 digest is already due. Saving does not cancel it; the next check still catches it up.',
    )
    expect(text(wrapper, 'schedule-next-due')).not.toContain('missed')
    wrapper.unmount()
  })

  it('shows the note on live source settings always, and the 20-story cap only for Juya all', async () => {
    const capped = await mountPanel(true)
    expect(capped.wrapper.find('[data-od-id="schedule-juya-cap"]').exists()).toBe(true)
    expect(capped.wrapper.get('[data-od-id="schedule-juya-cap"]').text()).toContain('20 Juya stories')
    expect(capped.wrapper.text()).toContain('Item counts and output language follow your Sources settings.')
    capped.wrapper.unmount()

    const plain = await mountPanel(false)
    expect(plain.wrapper.find('[data-od-id="schedule-juya-cap"]').exists()).toBe(false)
    plain.wrapper.unmount()
  })

  it('drops the cap note when Juya is not selected', async () => {
    const { wrapper } = await mountPanel(true)

    await wrapper.get('[data-od-id="schedule-sources"] input[value="juya"]').setValue(false)

    expect(wrapper.find('[data-od-id="schedule-juya-cap"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('SchedulePanel saving', () => {
  it('saves the schedule with the trimmed topic and announces it', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-topic"]').setValue('  open-weight models ')
    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')
    await flushPromises()

    expect(deps.saveSchedule).toHaveBeenCalledWith({
      enabled: true,
      time: '08:00',
      timezone: 'Asia/Shanghai',
      sources: ['juya'],
      topic: 'open-weight models',
    })
    expect(text(wrapper, 'schedule-announcer')).toContain('Schedule saved.')
    wrapper.unmount()
  })

  it('refuses a malformed time without saving', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-time"]').setValue('')
    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')

    expect(deps.saveSchedule).not.toHaveBeenCalled()
    expect(wrapper.get('[role="alert"]').text()).toContain('HH:MM')
    wrapper.unmount()
  })

  it('refuses to save with no source selected', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-sources"] input[value="juya"]').setValue(false)
    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')

    expect(deps.saveSchedule).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Choose at least one source.')
    wrapper.unmount()
  })

  it('warns that a new destination cancels the pending retry, and only once the address changes', async () => {
    const { wrapper } = await mountPanel()
    expect(wrapper.find('[data-od-id="destination-change-warning"]').exists()).toBe(false)

    await wrapper.get('[data-od-id="email-recipient"]').setValue('new-owner@example.com')

    expect(wrapper.find('[data-od-id="destination-change-warning"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('saves a channel through the store and announces the result', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="save-channel-email"]').trigger('click')
    await flushPromises()

    expect(deps.saveChannel).toHaveBeenCalledWith(
      'email',
      expect.objectContaining({ host: 'smtp.example.com', recipient: 'owner@example.com' }),
    )
    expect(text(wrapper, 'schedule-announcer')).toContain('Email saved.')
    wrapper.unmount()
  })
})

describe('SchedulePanel preview', () => {
  const sourceBox = '[data-od-id="schedule-sources"] input[value="juya"]'
  const saveDisabled = (wrapper: Awaited<ReturnType<typeof mountPanel>>['wrapper']) =>
    wrapper.get('[data-od-id="schedule-save"]').attributes('disabled') !== undefined

  it('asks again when a source is ticked, and sends nothing without one', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get(sourceBox).setValue(false)
    deps.previewSchedule.mockClear()
    await wrapper.get('[data-od-id="schedule-time"]').setValue('09:00')
    await flushPromises()

    expect(deps.previewSchedule).not.toHaveBeenCalled()
    expect(text(wrapper, 'schedule-next-due')).toContain(
      'Choose at least one source to see the next digest.',
    )
    expect(saveDisabled(wrapper)).toBe(false)

    await wrapper.get(sourceBox).setValue(true)
    await flushPromises()

    expect(text(wrapper, 'schedule-next-due')).toContain('09:00')
  })

  it('disables Save only while the preview is pending', async () => {
    const { wrapper, deps } = await mountPanel()
    let answer: (value: { next_due_at: string; owed_date: null }) => void = () => {}
    deps.previewSchedule.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)))

    await wrapper.get('[data-od-id="schedule-time"]').setValue('09:00')
    expect(saveDisabled(wrapper)).toBe(true)

    answer({ next_due_at: '2026-12-29T09:00:00+08:00', owed_date: null })
    await flushPromises()
    expect(saveDisabled(wrapper)).toBe(false)
  })

  it('lets Save turn the schedule off while a preview is pending', async () => {
    const { wrapper, deps } = await mountPanel()
    deps.previewSchedule.mockReturnValueOnce(new Promise(() => {}))
    await wrapper.get('[data-od-id="schedule-time"]').setValue('09:00')

    await wrapper.get('[data-od-id="schedule-enabled"]').trigger('click')

    expect(saveDisabled(wrapper)).toBe(false)
  })

  it('shows the next due time again after closing and reopening', async () => {
    const { wrapper, deps } = await mountPanel()
    wrapper.unmount()

    const reopened = mount(SchedulePanel, { props: { juyaAll: false }, attachTo: document.body })
    mounted.push(reopened)
    await flushPromises()

    expect(deps.getStatus).toHaveBeenCalledTimes(2)
    expect(text(reopened, 'schedule-next-due')).toContain('08:00')
  })
})

describe('SchedulePanel retry', () => {
  it('keeps unsaved channel input when Retry follows a failed refresh', async () => {
    const { wrapper, deps } = await mountPanel()
    const store = hoisted.store as ReturnType<typeof createScheduleController>
    await wrapper.get('[data-od-id="whatsapp-destination"]').setValue('+15557770000')
    deps.getStatus.mockRejectedValueOnce(new Error('Backend is down'))
    await store.refresh()
    await flushPromises()

    const retry = wrapper.findAll('button').find((button) => button.text() === 'Retry')
    await retry!.trigger('click')
    await flushPromises()

    expect(store.loadError).toBeNull()
    expect(store.channelDrafts.whatsapp.destination).toBe('+15557770000')
  })
})

describe('SchedulePanel reload', () => {
  it('disables the schedule and channel controls while reloading', async () => {
    const { wrapper, deps } = await mountPanel()
    const store = hoisted.store as ReturnType<typeof createScheduleController>
    deps.getStatus.mockReturnValueOnce(new Promise(() => {}))

    void store.load()
    await flushPromises()

    const controls = wrapper.findAll(
      [
        '[data-od-id="schedule-form"] input',
        '[data-od-id="schedule-form"] select',
        '[data-od-id="schedule-enabled"]',
        '[data-od-id="schedule-save"]',
        '[data-od-id^="channel-"] input',
        '[data-od-id^="channel-"] select',
        '[data-od-id^="channel-"] button',
      ].join(),
    )
    expect(controls.length).toBeGreaterThan(10)
    for (const control of controls) {
      expect(control.attributes('disabled'), control.html()).toBeDefined()
    }
  })

  it('keeps a save that was still in flight when the tab was closed and reopened', async () => {
    let saved = SCHEDULE
    let release = () => {}
    const { wrapper, deps } = await mountPanel()
    deps.getSchedule.mockImplementation(async () => saved)
    deps.saveSchedule.mockImplementation(async (body) => {
      await new Promise<void>((resolve) => (release = resolve))
      saved = { ...SCHEDULE, ...body } as typeof SCHEDULE
      return saved
    })
    await wrapper.get('[data-od-id="schedule-time"]').setValue('09:30')
    await flushPromises()
    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')
    wrapper.unmount()

    const reopened = mount(SchedulePanel, { props: { juyaAll: false }, attachTo: document.body })
    mounted.push(reopened)
    await flushPromises()
    release()
    await flushPromises()

    expect(
      (reopened.get('[data-od-id="schedule-time"]').element as HTMLInputElement).value,
    ).toBe('09:30')
  })
})

describe('SchedulePanel unsaved secrets', () => {
  it('forgets all typed secrets on close and keeps the other drafts', async () => {
    const { wrapper } = await mountPanel()
    const store = hoisted.store as ReturnType<typeof createScheduleController>
    store.channelDrafts.email.password = 'a'
    store.channelDrafts.wecom.webhookUrl = 'b'
    store.channelDrafts.whatsapp.accountSid = 'c'
    store.channelDrafts.whatsapp.authToken = 'd'
    store.channelDrafts.email.host = 'smtp.typed.example'

    wrapper.unmount()

    expect(store.channelDrafts.email.password).toBe('')
    expect(store.channelDrafts.wecom.webhookUrl).toBe('')
    expect(store.channelDrafts.whatsapp.accountSid).toBe('')
    expect(store.channelDrafts.whatsapp.authToken).toBe('')
    expect(store.channelDrafts.email.host).toBe('smtp.typed.example')
  })
})

describe('SchedulePanel channel actions', () => {
  it('sends a test and announces the provider answer', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="send-test-wecom"]').trigger('click')
    await flushPromises()

    expect(deps.testChannel).toHaveBeenCalledWith('wecom')
    expect(text(wrapper, 'schedule-announcer')).toContain('Accepted by provider')
    wrapper.unmount()
  })

  it('confirms the accepted test by its test_id', async () => {
    const pending = CHANNELS.map((row) =>
      row.channel === 'email'
        ? { ...row, state: 'awaiting_confirmation', confirmed_at: null, pending_test_id: 7 }
        : row,
    )
    const { wrapper, deps } = await mountPanel(false, { list: list({ channels: pending }) })

    await wrapper.get('[data-od-id="confirm-test-email"]').trigger('click')
    await flushPromises()

    expect(deps.confirmChannel).toHaveBeenCalledWith('email', 7)
    wrapper.unmount()
  })

  it('blocks confirming a WeCom test that another tab replaced', async () => {
    const pending = (id: number) =>
      CHANNELS.map((row) =>
        row.channel === 'wecom'
          ? { ...row, state: 'awaiting_confirmation', confirmed_at: null, pending_test_id: id }
          : row,
      )
    const { wrapper, deps } = await mountPanel(false, { list: list({ channels: pending(7) }) })

    deps.listChannels.mockResolvedValue(list({ channels: pending(8) }))
    await (hoisted.store as ReturnType<typeof createScheduleController>).refresh()
    await flushPromises()

    const confirm = wrapper.get('[data-od-id="confirm-test-wecom"]')
    expect(confirm.attributes('disabled')).toBeDefined()
    expect(
      wrapper.get('[data-od-id="resend-test-wecom"]').attributes('disabled'),
    ).toBeUndefined()
    expect(text(wrapper, 'test-awaiting-wecom')).toContain('changed in another tab')
  })

  it('turns an off channel on', async () => {
    const off = CHANNELS.map((row) =>
      row.channel === 'email' ? { ...row, state: 'off', enabled: false } : row,
    )
    const { wrapper, deps } = await mountPanel(false, { list: list({ channels: off }) })

    await wrapper.get('[data-od-id="enable-channel-email"]').trigger('click')
    await flushPromises()

    expect(deps.setChannelEnabled).toHaveBeenCalledWith('email', true)
    expect(text(wrapper, 'schedule-announcer')).toContain('Email turned on.')
    wrapper.unmount()
  })

  it('deletes an unreadable secret and never shows its value', async () => {
    const unreadable = CHANNELS.map((row) =>
      row.channel === 'email' ? { ...row, state: 'unreadable' } : row,
    )
    const { wrapper, deps } = await mountPanel(false, {
      list: list({ channels: unreadable, secrets: { ...SECRETS, SMTP_PASSWORD: 'unreadable' } }),
      status: status({
        channels: [
          { channel: 'email', state: 'unreadable', enabled: false, confirmed_at: null, reason: null },
          ...status().channels.slice(1),
        ],
      }),
    })

    expect(wrapper.get('[data-od-id="channel-unreadable-email"]').attributes('role')).toBe('alert')
    await wrapper.get('[data-od-id="delete-secret-email"]').trigger('click')
    await flushPromises()

    expect(deps.deleteSecret).toHaveBeenCalledWith('SMTP_PASSWORD')
    wrapper.unmount()
  })

  it('disables secret inputs and explains it when the server has no secret key', async () => {
    const { wrapper } = await mountPanel(false, { list: list({ secretKey: false }) })

    expect((wrapper.get('#sec-email-password').element as HTMLInputElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('Secrets are read-only.')
    wrapper.unmount()
  })

  it('shows the WhatsApp not-ready copy for a channel without an approved template', async () => {
    const { wrapper } = await mountPanel()

    expect(text(wrapper, 'whatsapp-not-ready')).toContain('approved WhatsApp template')
    wrapper.unmount()
  })
})

describe('SchedulePanel delivery status and setup', () => {
  it('lists delivery records only, and keeps the last run under last outcome', async () => {
    const { wrapper } = await mountPanel(false, {
      status: status({
        last_run: {
          date: '2026-12-27',
          status: 'missed',
          reason: 'PC was off until after midnight.',
          scheduled_for: '2026-12-27T08:00:00+08:00',
          collected_at: null,
        },
      }),
    })

    expect(wrapper.findAll('[data-od-id="delivery-history"] tbody tr')).toHaveLength(2)
    expect(text(wrapper, 'schedule-last-outcome')).toContain('Missed')
    expect(text(wrapper, 'schedule-last-outcome')).toContain('PC was off until after midnight.')
    expect(text(wrapper, 'delivery-history')).not.toContain('PC was off')
    expect(text(wrapper, 'schedule-last-check')).not.toContain('Missed')
    wrapper.unmount()
  })

  it('warns after 45 minutes without a check and focuses the setup script from its action', async () => {
    const { wrapper } = await mountPanel(false, { status: status({ check_stale: true }) })

    const warning = wrapper.get('[data-od-id="schedule-stale-warning"]')
    expect(warning.attributes('role')).toBe('alert')
    expect(warning.text()).toContain('No check in the last 45 minutes.')

    await wrapper.get('[data-od-id="schedule-stale-setup"]').trigger('click')

    expect(document.activeElement).toBe(
      wrapper.get('[data-od-id="generate-setup-script"]').element,
    )
    wrapper.unmount()
  })

  it('shows no stale warning while checks are recent', async () => {
    const { wrapper } = await mountPanel()

    expect(wrapper.find('[data-od-id="schedule-stale-warning"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('runs a dry run and shows that nothing was sent', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-dry-run"]').trigger('click')
    await flushPromises()

    expect(deps.dryRun).toHaveBeenCalledTimes(1)
    expect(text(wrapper, 'schedule-dry-run-result')).toContain('Due: no.')
    expect(text(wrapper, 'schedule-dry-run-result')).toContain('Nothing was collected or sent.')
    wrapper.unmount()
  })

  it('generates the setup script and names its file', async () => {
    const { wrapper, deps } = await mountPanel()

    await wrapper.get('[data-od-id="generate-setup-script"]').trigger('click')
    await flushPromises()

    expect(deps.setupScript).toHaveBeenCalledTimes(1)
    const preview = wrapper.get('[data-od-id="setup-script-preview"]')
    expect(preview.text()).toContain('setup-scheduled-digest.ps1')
    expect(wrapper.find('[data-od-id="setup-script-copy"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="setup-script-download"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows the server refusal of the setup script inline', async () => {
    const { wrapper, deps } = await mountPanel()
    deps.setupScript.mockRejectedValueOnce(
      new ScheduleRequestError('A task with this name exists with different settings.', 409),
    )

    await wrapper.get('[data-od-id="generate-setup-script"]').trigger('click')
    await flushPromises()

    expect(text(wrapper, 'schedule-setup')).toContain(
      'A task with this name exists with different settings.',
    )
    expect(wrapper.find('[data-od-id="setup-script-preview"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('SchedulePanel remote view', () => {
  it('hides sources, topic and destinations, shows vm values, and disables every control', async () => {
    const { wrapper, deps } = await mountPanel(false, {
      status: status({ can_manage: false }),
      list: null,
    })

    expect(deps.listChannels).not.toHaveBeenCalled()
    expect(deps.getSchedule).not.toHaveBeenCalled()
    expect(text(wrapper, 'schedule-remote-readonly')).toContain('hidden')
    expect(wrapper.find('[data-od-id="schedule-sources"]').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="schedule-topic"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('owner@example.com')
    expect(wrapper.text()).not.toContain('smtp.example.com')
    expect((wrapper.get('[data-od-id="schedule-time"]').element as HTMLInputElement).value).toBe(
      '08:00',
    )
    expect(wrapper.get('[data-od-id="schedule-time"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="schedule-timezone"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="schedule-enabled"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="schedule-enabled"]').attributes('aria-checked')).toBe('true')
    expect(text(wrapper, 'schedule-next-due')).toContain('Asia/Shanghai')
    expect(wrapper.get('[data-od-id="schedule-save"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="generate-setup-script"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Active')
    expect(wrapper.find('[data-od-id="delivery-history"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('SchedulePanel status announcements', () => {
  it('renders one polite status region for the panel', async () => {
    const { wrapper } = await mountPanel()

    const region = wrapper.get('[data-od-id="schedule-announcer"]')
    expect(region.attributes('role')).toBe('status')
    expect(region.attributes('aria-live')).toBe('polite')
    expect(wrapper.findAll('[role="status"]')).toHaveLength(1)
    wrapper.unmount()
  })
})

describe('SchedulePanel review fixes', () => {
  it('says the times are in the schedule zone', async () => {
    const { wrapper } = await mountPanel()

    expect(wrapper.text()).toContain('Times are in Asia/Shanghai.')
    wrapper.unmount()
  })

  it('explains when a change takes effect', async () => {
    const { wrapper } = await mountPanel()

    expect(wrapper.text()).toContain('Changes apply from the next future time.')
    wrapper.unmount()
  })

  it('shows scheduled attempts out of three', async () => {
    const { wrapper } = await mountPanel(false, { records: [RECORDS[0]] })

    expect(text(wrapper, 'delivery-history')).toContain('1 of 3')
    wrapper.unmount()
  })

  it('keeps Saved. only until the schedule is edited again', async () => {
    const { wrapper } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.key-actions').text()).toContain('Saved.')

    await wrapper.get('[data-od-id="schedule-topic"]').setValue('open models')
    await flushPromises()
    expect(wrapper.get('.key-actions').text()).not.toContain('Saved.')
    wrapper.unmount()
  })

  it('lists the sources in the composer order, each with its logo', async () => {
    const { wrapper } = await mountPanel()

    const labels = wrapper.findAll('[data-od-id="schedule-sources"] label').map((label) => label.text())
    expect(labels).toEqual(['Juya', 'Hugging Face', 'OpenRouter', 'GitHub', 'Zhihu'])
    expect(wrapper.findAll('[data-od-id="schedule-sources"] img')).toHaveLength(5)
    wrapper.unmount()
  })

  it('drops the Saved. note from a channel once its draft is edited', async () => {
    const { wrapper } = await mountPanel()

    await wrapper.get('[data-od-id="save-channel-email"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-od-id="channel-email"]').text()).toContain('Saved.')

    await wrapper.get('#email-recipient').setValue('other@example.com')
    await flushPromises()
    expect(wrapper.get('[data-od-id="channel-email"]').text()).not.toContain('Saved.')
    wrapper.unmount()
  })
})

describe('SchedulePanel against the prototype', () => {
  it('dates deliveries and tests the same way, in the schedule zone', async () => {
    const { wrapper } = await mountPanel()

    const dates = wrapper.findAll('[data-od-id="delivery-history"] td.mono').map((cell) => cell.text())
    expect(dates).toEqual(['Dec 28 · 08:01', 'Dec 27 · 13:02'])
    wrapper.unmount()
  })

  it('keeps only the scheduled day when the delivery falls on another day in the zone', async () => {
    const { wrapper } = await mountPanel(false, {
      records: [{ ...RECORDS[0], created_at: '2026-12-29T01:00:00+08:00' }],
    })

    expect(wrapper.get('[data-od-id="delivery-history"] td.mono').text()).toBe('Dec 28')
    wrapper.unmount()
  })

  it('explains when a change takes effect after the next digest line', async () => {
    const { wrapper } = await mountPanel()

    const next = wrapper.get('[data-od-id="schedule-next-due"]').element
    expect(next.nextElementSibling?.textContent).toContain('Changes apply from the next future time.')
    wrapper.unmount()
  })

  it('shows a failed schedule save beside its button', async () => {
    const { wrapper, deps } = await mountPanel()
    deps.saveSchedule.mockRejectedValueOnce(new Error('offline'))

    await wrapper.get('[data-od-id="schedule-save"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-od-id="schedule-form"] .key-actions [role="alert"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('SchedulePanel late times and retries', () => {
  it.each(['23:46', '23:59'])('warns that %s can be missed by the 15-minute checks', async (time) => {
    const { wrapper } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-time"]').setValue(time)

    expect(text(wrapper, 'schedule-late-time')).toContain('23:45 or earlier')
  })

  it.each(['23:45', '08:00', '00:00'])('does not warn about %s', async (time) => {
    const { wrapper } = await mountPanel()

    await wrapper.get('[data-od-id="schedule-time"]').setValue(time)

    expect(wrapper.find('[data-od-id="schedule-late-time"]').exists()).toBe(false)
  })

  it('shows when a pending retry may run, in the schedule zone, beside its error', async () => {
    const retry = {
      ...RECORDS[0],
      status: 'retryable',
      next_attempt_at: '2026-12-28T00:16:00Z',
      error: 'The server was busy.',
    }
    const { wrapper } = await mountPanel(false, { records: [retry] })

    const row = wrapper.get('[data-od-id="delivery-retryable"]')
    expect(row.text()).toContain('The server was busy.')
    expect(row.get('[data-od-id="delivery-next-attempt"]').text()).toBe('Retry after Dec 28 · 08:16')
  })

  it('shows no retry time for a record that is not waiting to retry', async () => {
    const accepted = { ...RECORDS[0], next_attempt_at: '2026-12-28T00:16:00Z' }
    const { wrapper } = await mountPanel(false, { records: [accepted] })

    expect(wrapper.find('[data-od-id="delivery-next-attempt"]').exists()).toBe(false)
  })
})
