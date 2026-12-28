import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as sdk from '@/api/generated/sdk.gen'
import type {
  ChannelListOut,
  ChannelOut,
  ScheduleIn,
  ScheduleStatusOut,
} from '@/api/generated/types.gen'
import {
  ScheduleRequestError,
  createScheduleController,
  defaultScheduleDeps,
  useScheduleStore,
  type ScheduleDeps,
} from '@/stores/schedule'

vi.mock('@/api/generated/sdk.gen', () => ({
  getStatusApiV1ScheduleStatusGet: vi.fn(),
  listRecordsApiV1ScheduleRecordsGet: vi.fn(),
  getScheduleApiV1ScheduleGet: vi.fn(),
  saveScheduleApiV1SchedulePut: vi.fn(),
  previewScheduleApiV1SchedulePreviewPost: vi.fn(),
  listChannelsApiV1ScheduleChannelsGet: vi.fn(),
  saveChannelApiV1ScheduleChannelsChannelPut: vi.fn(),
  setChannelEnabledApiV1ScheduleChannelsChannelEnabledPut: vi.fn(),
  deleteSecretApiV1ScheduleSecretsNameDelete: vi.fn(),
  testChannelApiV1ScheduleChannelsChannelTestPost: vi.fn(),
  confirmChannelApiV1ScheduleChannelsChannelConfirmPost: vi.fn(),
  getDryRunApiV1ScheduleDryRunGet: vi.fn(),
  getSetupScriptApiV1ScheduleSetupScriptGet: vi.fn(),
}))

function channel(name: ChannelOut['channel'], extra: Partial<ChannelOut> = {}): ChannelOut {
  return {
    channel: name,
    state: 'not_configured',
    enabled: false,
    confirmed_at: null,
    reason: null,
    settings: {},
    pending_test_id: null,
    ...extra,
  }
}

const EMAIL = channel('email', {
  state: 'awaiting_confirmation',
  settings: {
    host: 'smtp.example.com',
    port: 465,
    tls_mode: 'implicit',
    username: 'me',
    sender: 'me@example.com',
    recipient: 'you@example.com',
  },
  pending_test_id: 12,
})

const CHANNELS: ChannelListOut = {
  secret_key_configured: true,
  secrets: {
    SMTP_PASSWORD: 'set',
    WECOM_WEBHOOK_URL: 'set',
    TWILIO_ACCOUNT_SID: 'unset',
    TWILIO_AUTH_TOKEN: 'unset',
  },
  channels: [
    EMAIL,
    channel('wecom', { state: 'active', enabled: true }),
    channel('whatsapp'),
  ],
}

const STATUS: ScheduleStatusOut = {
  can_manage: true,
  enabled: true,
  time: '08:00',
  timezone: 'UTC',
  next_due_at: null,
  last_checked_at: null,
  check_stale: true,
  last_run: null,
  last_delivery: null,
  channels: CHANNELS.channels.map(({ channel, state, enabled, confirmed_at, reason }) => ({
    channel,
    state,
    enabled,
    confirmed_at,
    reason,
  })),
}

const SCHEDULE = { enabled: true, time: '08:00', timezone: 'UTC', sources: ['github'], topic: null }

function deps(overrides: Partial<ScheduleDeps> = {}): ScheduleDeps {
  return {
    getStatus: vi.fn(async () => STATUS),
    listRecords: vi.fn(async () => []),
    getSchedule: vi.fn(async () => SCHEDULE),
    listChannels: vi.fn(async () => CHANNELS),
    saveSchedule: vi.fn(async (body: ScheduleIn) => ({ ...body, topic: body.topic ?? null })),
    previewSchedule: vi.fn(async () => ({ next_due_at: '2026-12-29T09:00:00Z', owed_date: null })),
    saveChannel: vi.fn(async () => EMAIL),
    setChannelEnabled: vi.fn(async () => EMAIL),
    deleteSecret: vi.fn(async () => {}),
    testChannel: vi.fn(async () => ({
      channel: 'email' as const,
      status: 'accepted' as const,
      error: null,
      test_id: 13,
    })),
    confirmChannel: vi.fn(async () => EMAIL),
    dryRun: vi.fn(async () => ({
      due: false,
      reason: 'not_due' as const,
      action: 'none' as const,
      next_due_at: null,
    })),
    setupScript: vi.fn(async () => ({ script: 'Register-ScheduledTask', filename: 'setup.ps1' })),
    ...overrides,
  }
}

async function loaded(overrides: Partial<ScheduleDeps> = {}) {
  const calls = deps(overrides)
  const controller = createScheduleController(calls)
  await controller.load()
  return { controller, calls }
}

describe('createScheduleController', () => {
  it('fills the drafts from the saved data and leaves secrets blank', async () => {
    const { controller } = await loaded()

    expect(controller.vm?.lastCheck.stale).toBe(true)
    expect(controller.scheduleDraft).toEqual({
      enabled: true,
      time: '08:00',
      timezone: 'UTC',
      sources: ['github'],
      topic: '',
    })
    expect(controller.channelDrafts.email).toEqual({
      host: 'smtp.example.com',
      port: '465',
      tlsMode: 'implicit',
      username: 'me',
      sender: 'me@example.com',
      recipient: 'you@example.com',
      password: '',
    })
    expect(controller.channelDrafts.wecom).toEqual({ webhookUrl: '' })
    expect(controller.scheduleDirty).toBe(false)
    expect(controller.channelDirty).toEqual({ email: false, wecom: false, whatsapp: false })
  })

  it('reports a failed load', async () => {
    const { controller } = await loaded({
      getStatus: async () => {
        throw new Error('Backend is down')
      },
    })

    expect(controller.loadError).toBe('Backend is down')
    expect(controller.vm).toBeNull()
    expect(controller.loading).toBe(false)
  })

  it('gives a remote client status and records only, and writes nothing', async () => {
    const { controller, calls } = await loaded({
      getStatus: async () => ({ ...STATUS, can_manage: false }),
    })

    await controller.saveSchedule()
    await controller.previewSchedule()
    await controller.saveChannel('email')
    await controller.sendTest('email')
    await controller.confirmTest('email')
    await controller.setChannelEnabled('wecom', false)
    await controller.deleteSecret('wecom', 'WECOM_WEBHOOK_URL')
    await controller.runDryRun()
    await controller.generateSetupScript()

    expect(controller.vm?.readOnly).toBe(true)
    expect(controller.loadError).toBeNull()
    for (const name of [
      'getSchedule',
      'listChannels',
      'saveSchedule',
      'previewSchedule',
      'saveChannel',
      'testChannel',
      'confirmChannel',
      'setChannelEnabled',
      'deleteSecret',
      'dryRun',
      'setupScript',
    ] as const) {
      expect(calls[name], name).not.toHaveBeenCalled()
    }
  })

  it('previews the next due time for the unsaved draft', async () => {
    const { controller, calls } = await loaded()
    controller.scheduleDraft.time = '09:00'
    controller.scheduleDraft.topic = '  agents  '

    await controller.previewSchedule()

    expect(calls.previewSchedule).toHaveBeenCalledWith({
      enabled: true,
      time: '09:00',
      timezone: 'UTC',
      sources: ['github'],
      topic: 'agents',
    })
    expect(controller.preview).toEqual({ nextDueAt: '2026-12-29T09:00:00Z', owedDate: null })
    expect(calls.saveSchedule).not.toHaveBeenCalled()
  })

  it('ignores a slower, older preview answer', async () => {
    let release = () => {}
    let count = 0
    const { controller } = await loaded({
      previewSchedule: async () => {
        count += 1
        if (count === 1) {
          await new Promise<void>((resolve) => (release = resolve))
          return { next_due_at: 'old', owed_date: null }
        }
        return { next_due_at: 'new', owed_date: null }
      },
    })

    const first = controller.previewSchedule()
    await controller.previewSchedule()
    release()
    await first

    expect(controller.preview?.nextDueAt).toBe('new')
  })

  it('saves the schedule and clears the dirty mark', async () => {
    const { controller, calls } = await loaded()
    controller.scheduleDraft.time = '09:00'
    expect(controller.scheduleDirty).toBe(true)

    await controller.saveSchedule()

    expect(calls.saveSchedule).toHaveBeenCalledWith({ ...SCHEDULE, time: '09:00', topic: null })
    expect(controller.scheduleSaved).toBe(true)
    expect(controller.scheduleDirty).toBe(false)
  })

  it('keeps the schedule input and shows the reason when the save is refused', async () => {
    const { controller } = await loaded({
      saveSchedule: async () => {
        throw new ScheduleRequestError('Unknown timezone', 400)
      },
    })
    controller.scheduleDraft.timezone = 'Mars/Base'

    await controller.saveSchedule()

    expect(controller.scheduleError).toBe('Unknown timezone')
    expect(controller.scheduleDraft.timezone).toBe('Mars/Base')
    expect(controller.scheduleSaved).toBe(false)
  })

  it('warns about a changed destination, but not for other edits', async () => {
    const { controller } = await loaded()

    controller.channelDrafts.email.host = 'smtp.other.example'
    expect(controller.destinationWarnings.email).toBe(false)

    controller.channelDrafts.email.recipient = 'else@example.com'
    controller.channelDrafts.wecom.webhookUrl = 'https://qyapi.example/hook'
    controller.channelDrafts.whatsapp.destination = '+15550001111'

    // WhatsApp has no saved destination yet, so nothing can be cancelled.
    expect(controller.destinationWarnings).toEqual({ email: true, wecom: true, whatsapp: false })
  })

  it('sends channel settings with the typed secret, then clears it', async () => {
    const { controller, calls } = await loaded()
    controller.channelDrafts.email.username = ''
    controller.channelDrafts.email.password = 'hunter2'

    await controller.saveChannel('email')

    expect(calls.saveChannel).toHaveBeenCalledWith('email', {
      host: 'smtp.example.com',
      port: 465,
      tls_mode: 'implicit',
      sender: 'me@example.com',
      recipient: 'you@example.com',
      password: 'hunter2',
    })
    expect(controller.channelDrafts.email.password).toBe('')
    expect(controller.channelSaved.email).toBe(true)
  })

  it('omits blank secrets so the saved ones are kept', async () => {
    const { controller, calls } = await loaded()

    await controller.saveChannel('wecom')

    expect(calls.saveChannel).toHaveBeenCalledWith('wecom', {})
  })

  it('keeps channel input and shows the reason when the save is refused', async () => {
    const { controller } = await loaded({
      saveChannel: async () => {
        throw new ScheduleRequestError('No encryption key is configured, so secrets cannot be saved', 409)
      },
    })
    controller.channelDrafts.email.password = 'hunter2'
    controller.channelDrafts.email.recipient = 'new@example.com'

    await controller.saveChannel('email')

    expect(controller.channelErrors.email).toBe(
      'No encryption key is configured, so secrets cannot be saved',
    )
    expect(controller.channelDrafts.email).toMatchObject({
      password: 'hunter2',
      recipient: 'new@example.com',
    })
    expect(controller.busy.email).toBeUndefined()
  })

  it('refuses a port that is not a whole number without calling the server', async () => {
    const { controller, calls } = await loaded()
    controller.channelDrafts.email.port = 'abc'

    await controller.saveChannel('email')

    expect(controller.channelErrors.email).toBe('SMTP port must be from 1 to 65535')
    expect(calls.saveChannel).not.toHaveBeenCalled()
  })

  it('does not overwrite another channel’s unsaved input when one channel is saved', async () => {
    const { controller } = await loaded()
    controller.channelDrafts.whatsapp.sender = '+15550002222'
    controller.scheduleDraft.topic = 'unsaved'

    await controller.saveChannel('email')

    expect(controller.channelDrafts.whatsapp.sender).toBe('+15550002222')
    expect(controller.scheduleDraft.topic).toBe('unsaved')
  })

  it('records the test result for the channel', async () => {
    const { controller, calls } = await loaded({
      testChannel: vi.fn(async () => ({
        channel: 'email' as const,
        status: 'failed' as const,
        error: 'Authentication rejected',
        test_id: 13,
      })),
    })

    await controller.sendTest('email')

    expect(calls.testChannel).toHaveBeenCalledWith('email')
    expect(controller.testResults.email).toEqual({
      testId: 13,
      status: 'failed',
      statusLabel: 'Failed',
      error: 'Authentication rejected',
    })
    expect(calls.getStatus).toHaveBeenCalledTimes(2)
  })

  it('confirms the accepted test this view shows', async () => {
    const { controller, calls } = await loaded()

    await controller.confirmTest('email')

    expect(calls.confirmChannel).toHaveBeenCalledWith('email', 12)
    expect(controller.channelErrors.email).toBeUndefined()
  })

  it('does not confirm when no accepted test is waiting', async () => {
    const { controller, calls } = await loaded()

    await controller.confirmTest('wecom')

    expect(calls.confirmChannel).not.toHaveBeenCalled()
    expect(controller.channelErrors.wecom).toBe('Send a test first.')
  })

  it('shows why a confirmation was refused and reloads the channel state', async () => {
    const { controller, calls } = await loaded({
      confirmChannel: async () => {
        throw new ScheduleRequestError('The destination changed; send a new test', 409)
      },
    })

    await controller.confirmTest('email')

    expect(controller.channelErrors.email).toBe('The destination changed; send a new test')
    expect(calls.listChannels).toHaveBeenCalledTimes(2)
  })

  it('enables, disables and deletes a secret through the server', async () => {
    const { controller, calls } = await loaded()

    await controller.setChannelEnabled('wecom', false)
    await controller.deleteSecret('wecom', 'WECOM_WEBHOOK_URL')

    expect(calls.setChannelEnabled).toHaveBeenCalledWith('wecom', false)
    expect(calls.deleteSecret).toHaveBeenCalledWith('WECOM_WEBHOOK_URL')
    expect(calls.listChannels).toHaveBeenCalledTimes(3)
  })

  it('keeps the dry run and setup script results, or their reasons', async () => {
    const { controller } = await loaded()
    await controller.runDryRun()
    await controller.generateSetupScript()

    expect(controller.dryRunResult).toEqual({
      due: false,
      reason: 'not_due',
      action: 'none',
      nextDueAt: null,
    })
    expect(controller.setupScript).toEqual({ script: 'Register-ScheduledTask', filename: 'setup.ps1' })

    const failing = await loaded({
      setupScript: async () => {
        throw new ScheduleRequestError('Fake mode uses a temporary database; no setup script', 409)
      },
    })
    await failing.controller.generateSetupScript()

    expect(failing.controller.setupScript).toBeNull()
    expect(failing.controller.setupError).toBe('Fake mode uses a temporary database; no setup script')
  })
})

function deferred<T>() {
  let resolve: (value: T) => void = () => {}
  const promise = new Promise<T>((done) => (resolve = done))
  return { promise, resolve }
}

describe('createScheduleController in-flight and stale data', () => {
  it('blanks the submitted password even when another field is edited during the save', async () => {
    const answer = deferred<ChannelOut>()
    const saveChannel = vi.fn<ScheduleDeps['saveChannel']>(() => answer.promise)
    const { controller } = await loaded({ saveChannel })
    controller.channelDrafts.email.host = 'smtp.a.example'
    controller.channelDrafts.email.password = 'hunter2'

    const saving = controller.saveChannel('email')
    controller.channelDrafts.email.host = 'smtp.b.example'
    answer.resolve({ ...EMAIL, settings: { ...EMAIL.settings, host: 'smtp.a.example' } })
    await saving

    expect(controller.channelDrafts.email.password).toBe('')
    expect(controller.channelDrafts.email.host).toBe('smtp.b.example')

    await controller.saveChannel('email')
    expect(saveChannel.mock.calls[1]?.[1]).not.toHaveProperty('password')
  })

  it('leaves no typed secret behind when a reload fails', async () => {
    const getStatus = vi.fn<ScheduleDeps['getStatus']>(async () => STATUS)
    const { controller } = await loaded({ getStatus })
    controller.channelDrafts.email.password = 'a'
    controller.channelDrafts.wecom.webhookUrl = 'b'
    controller.channelDrafts.whatsapp.accountSid = 'c'
    controller.channelDrafts.whatsapp.authToken = 'd'
    getStatus.mockRejectedValueOnce(new Error('Backend is down'))

    await controller.load()

    expect(controller.loadError).toBe('Backend is down')
    expect(controller.channelDrafts.email.password).toBe('')
    expect(controller.channelDrafts.wecom.webhookUrl).toBe('')
    expect(controller.channelDrafts.whatsapp.accountSid).toBe('')
    expect(controller.channelDrafts.whatsapp.authToken).toBe('')
  })

  it('takes the server value of a clean channel on refresh', async () => {
    const listChannels = vi.fn<ScheduleDeps['listChannels']>(async () => CHANNELS)
    const { controller } = await loaded({ listChannels })
    listChannels.mockResolvedValue({
      ...CHANNELS,
      channels: [
        { ...EMAIL, settings: { ...EMAIL.settings, recipient: 'b@example.com' }, pending_test_id: 20 },
        ...CHANNELS.channels.slice(1),
      ],
    })

    await controller.refresh()

    expect(controller.channelDrafts.email.recipient).toBe('b@example.com')
    expect(controller.channelDirty.email).toBe(false)
    expect(controller.vm?.channels[0]?.pendingTestId).toBe(20)
  })

  it('keeps a dirty draft on refresh and warns about the destination', async () => {
    const listChannels = vi.fn<ScheduleDeps['listChannels']>(async () => CHANNELS)
    const { controller } = await loaded({ listChannels })
    controller.channelDrafts.email.password = 'hunter2'
    listChannels.mockResolvedValue({
      ...CHANNELS,
      channels: [
        {
          ...EMAIL,
          settings: { ...EMAIL.settings, host: 'evil.example', recipient: 'b@example.com' },
        },
        ...CHANNELS.channels.slice(1),
      ],
    })

    await controller.refresh()

    expect(controller.channelDrafts.email).toMatchObject({
      host: 'smtp.example.com',
      recipient: 'you@example.com',
      password: 'hunter2',
    })
    expect(controller.destinationWarnings.email).toBe(true)
  })

  it('does not confirm a test while the channel has unsaved edits', async () => {
    const { controller, calls } = await loaded()
    controller.channelDrafts.email.recipient = 'else@example.com'

    await controller.confirmTest('email')

    expect(calls.confirmChannel).not.toHaveBeenCalled()
    expect(controller.channelErrors.email).toBe('Save your changes before confirming this test.')
  })

  it('hides the old preview while the next one is loading', async () => {
    const answer = deferred<{ next_due_at: string | null; owed_date: string | null }>()
    const previewSchedule = vi.fn<ScheduleDeps['previewSchedule']>(async () => ({
      next_due_at: 'old',
      owed_date: null,
    }))
    const { controller } = await loaded({ previewSchedule })
    await controller.previewSchedule()
    previewSchedule.mockReturnValueOnce(answer.promise)

    const pending = controller.previewSchedule()

    expect(controller.preview).toBeNull()
    expect(controller.previewLoading).toBe(true)
    answer.resolve({ next_due_at: 'new', owed_date: null })
    await pending
    expect(controller.preview?.nextDueAt).toBe('new')
    expect(controller.previewLoading).toBe(false)
  })

  it('ignores an answer that arrives after the preview was cleared', async () => {
    const answer = deferred<{ next_due_at: string | null; owed_date: string | null }>()
    const { controller } = await loaded({ previewSchedule: () => answer.promise })

    const pending = controller.previewSchedule()
    controller.clearPreview()

    expect(controller.previewLoading).toBe(false)
    answer.resolve({ next_due_at: 'late', owed_date: null })
    await pending
    expect(controller.preview).toBeNull()
  })

  it('changes nothing while a reload is in progress', async () => {
    const getStatus = vi.fn<ScheduleDeps['getStatus']>(async () => STATUS)
    const { controller, calls } = await loaded({ getStatus })
    getStatus.mockReturnValueOnce(new Promise(() => {}))

    void controller.load()
    await controller.saveSchedule()
    await controller.saveChannel('email')

    expect(calls.saveSchedule).not.toHaveBeenCalled()
    expect(calls.saveChannel).not.toHaveBeenCalled()
  })

  it('reads the channels only after a channel save in flight has landed', async () => {
    const answer = deferred<ChannelOut>()
    const { controller, calls } = await loaded({ saveChannel: () => answer.promise })

    const saving = controller.saveChannel('email')
    const loading = controller.load()
    await Promise.resolve()

    expect(calls.getStatus).toHaveBeenCalledTimes(1)
    answer.resolve(EMAIL)
    await Promise.all([saving, loading])
    expect(controller.loading).toBe(false)
  })
})

describe('createScheduleController WeCom test replaced elsewhere', () => {
  const STALE = 'This channel changed in another tab. Send a new test before confirming.'

  function wecomPending(id: number | null): ChannelListOut {
    return {
      ...CHANNELS,
      channels: [
        EMAIL,
        channel('wecom', { state: 'awaiting_confirmation', pending_test_id: id }),
        channel('whatsapp'),
      ],
    }
  }

  async function tabA() {
    const server = { pending: null as number | null }
    const listChannels = vi.fn(async () => wecomPending(server.pending))
    const accept = async () => ({
      channel: 'wecom' as const,
      status: 'accepted' as const,
      error: null,
      test_id: (server.pending = (server.pending ?? 0) + 1),
    })
    const testChannel = vi.fn<ScheduleDeps['testChannel']>(accept)
    const { controller, calls } = await loaded({ listChannels, testChannel })
    return { controller, calls, server, testChannel }
  }

  it('refuses to confirm another tab’s test until this tab sends a new one', async () => {
    const { controller, calls, server } = await tabA()
    await controller.sendTest('wecom')
    expect(controller.stalePendingTests.wecom).toBeFalsy()

    server.pending = 2
    await controller.refresh()
    await controller.confirmTest('wecom')

    expect(controller.stalePendingTests.wecom).toBe(true)
    expect(controller.channelErrors.wecom).toBe(STALE)
    expect(calls.confirmChannel).not.toHaveBeenCalled()

    await controller.sendTest('wecom')
    expect(controller.stalePendingTests.wecom).toBeFalsy()
    await controller.confirmTest('wecom')
    expect(calls.confirmChannel).toHaveBeenCalledExactlyOnceWith('wecom', 3)
  })

  it('flags a test that appears where this tab had seen none', async () => {
    const { controller, server } = await tabA()

    server.pending = 2
    await controller.refresh()
    expect(controller.stalePendingTests.wecom).toBe(true)

    server.pending = null
    await controller.refresh()
    expect(controller.stalePendingTests.wecom).toBeFalsy()
  })

  it('stays blocked when the new test or a blank save leaves the other test pending', async () => {
    const { controller, server, testChannel, calls } = await tabA()
    server.pending = 2
    await controller.refresh()

    testChannel.mockResolvedValueOnce({
      channel: 'wecom',
      status: 'failed',
      error: 'rejected',
      test_id: 3,
    })
    await controller.sendTest('wecom')
    vi.mocked(calls.saveChannel).mockResolvedValueOnce(
      channel('wecom', { state: 'awaiting_confirmation', pending_test_id: 2 }),
    )
    await controller.saveChannel('wecom')

    expect(controller.stalePendingTests.wecom).toBe(true)
  })

  it('clears the load error left by an in-flight save it waited for', async () => {
    const answer = deferred<ChannelOut>()
    const getStatus = vi.fn<ScheduleDeps['getStatus']>(async () => STATUS)
    const { controller } = await loaded({ getStatus, saveChannel: () => answer.promise })
    const saving = controller.saveChannel('email')
    const loading = controller.load()
    getStatus.mockRejectedValueOnce(new Error('Backend is down'))

    answer.resolve(EMAIL)
    await Promise.all([saving, loading])

    expect(controller.vm).not.toBeNull()
    expect(controller.loadError).toBeNull()
  })
})

describe('defaultScheduleDeps', () => {
  beforeEach(() => {
    vi.mocked(sdk.confirmChannelApiV1ScheduleChannelsChannelConfirmPost).mockReset()
  })

  it('names the accepted test when confirming and enables the channel', async () => {
    vi.mocked(sdk.confirmChannelApiV1ScheduleChannelsChannelConfirmPost).mockResolvedValue({
      data: EMAIL,
    } as never)

    await defaultScheduleDeps().confirmChannel('email', 12)

    expect(sdk.confirmChannelApiV1ScheduleChannelsChannelConfirmPost).toHaveBeenCalledWith({
      path: { channel: 'email' },
      body: { test_id: 12, enable: true },
    })
  })

  it('turns a refusal into its status and fixed reason', async () => {
    vi.mocked(sdk.confirmChannelApiV1ScheduleChannelsChannelConfirmPost).mockResolvedValue({
      error: { detail: 'No accepted test for this destination' },
      response: { status: 409 },
    } as never)

    await expect(defaultScheduleDeps().confirmChannel('email', 12)).rejects.toMatchObject({
      message: 'No accepted test for this destination',
      status: 409,
    })
  })
})

describe('useScheduleStore', () => {
  it('stays reactive through the Pinia store', async () => {
    setActivePinia(createPinia())
    vi.mocked(sdk.getStatusApiV1ScheduleStatusGet).mockResolvedValue({
      data: { ...STATUS, can_manage: false },
    } as never)
    vi.mocked(sdk.listRecordsApiV1ScheduleRecordsGet).mockResolvedValue({
      data: { records: [] },
    } as never)
    const store = useScheduleStore()

    await store.load()

    expect(store.vm?.readOnly).toBe(true)
  })

  it('exposes the draft and preview clearing actions', () => {
    setActivePinia(createPinia())
    const store = useScheduleStore()

    expect(store.clearSecretDrafts).toBeTypeOf('function')
    expect(store.clearPreview).toBeTypeOf('function')
  })
})

describe('saving a channel with missing fields', () => {
  const nothingSaved: ChannelListOut = {
    secret_key_configured: true,
    secrets: {
      SMTP_PASSWORD: 'unset',
      WECOM_WEBHOOK_URL: 'unset',
      TWILIO_ACCOUNT_SID: 'unset',
      TWILIO_AUTH_TOKEN: 'unset',
    },
    channels: [channel('email'), channel('wecom'), channel('whatsapp')],
  }

  it.each([
    [
      'email',
      'Enter a recipient address, like name@example.com. Enter the SMTP host. Enter the port as a number, like 465. Enter the SMTP password.',
    ],
    ['wecom', 'Paste the group bot’s webhook URL.'],
    [
      'whatsapp',
      'Enter the destination number. Enter the sender number. Enter the Account SID. Enter the auth token.',
    ],
  ] as const)('asks for what %s still needs instead of saving', async (name, message) => {
    const { controller, calls } = await loaded({ listChannels: async () => nothingSaved })

    await controller.saveChannel(name)

    expect(controller.channelErrors[name]).toBe(message)
    expect(controller.channelSaved[name]).toBeUndefined()
    expect(calls.saveChannel).not.toHaveBeenCalled()
  })

  it('rejects a recipient that is not an address', async () => {
    const { controller, calls } = await loaded()
    controller.channelDrafts.email.recipient = 'owner'

    await controller.saveChannel('email')

    expect(controller.channelErrors.email).toBe('Enter a recipient address, like name@example.com.')
    expect(calls.saveChannel).not.toHaveBeenCalled()
  })

  it('does not ask for a secret this PC cannot store', async () => {
    const { controller, calls } = await loaded({
      listChannels: async () => ({ ...nothingSaved, secret_key_configured: false }),
    })

    await controller.saveChannel('wecom')

    expect(calls.saveChannel).toHaveBeenCalledWith('wecom', {})
  })
})
