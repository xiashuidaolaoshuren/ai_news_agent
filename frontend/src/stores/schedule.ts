import { defineStore } from 'pinia'
import { computed, reactive, toRefs } from 'vue'

import {
  confirmChannelApiV1ScheduleChannelsChannelConfirmPost,
  deleteSecretApiV1ScheduleSecretsNameDelete,
  getDryRunApiV1ScheduleDryRunGet,
  getScheduleApiV1ScheduleGet,
  getSetupScriptApiV1ScheduleSetupScriptGet,
  getStatusApiV1ScheduleStatusGet,
  listChannelsApiV1ScheduleChannelsGet,
  listRecordsApiV1ScheduleRecordsGet,
  previewScheduleApiV1SchedulePreviewPost,
  saveChannelApiV1ScheduleChannelsChannelPut,
  saveScheduleApiV1SchedulePut,
  setChannelEnabledApiV1ScheduleChannelsChannelEnabledPut,
  testChannelApiV1ScheduleChannelsChannelTestPost,
} from '@/api/generated/sdk.gen'
import type {
  ChannelListOut,
  ChannelOut,
  ChannelTestOut,
  ChannelUpdateIn,
  DeliveryRecordOut,
  DryRunOut,
  ScheduleIn,
  ScheduleOut,
  SchedulePreviewOut,
  ScheduleStatusOut,
  SetupScriptOut,
} from '@/api/generated/types.gen'
import { setupApiClient } from '@/api/setupClient'
import {
  CHANNEL_NAMES,
  CHANNEL_SECRETS,
  toScheduleVm,
  toSetupScriptVm,
  toTestResultVm,
  type ChannelName,
  type ScheduleVm,
  type SecretName,
  type SetupScriptVm,
  type TestResultVm,
} from '@/vm/schedule'

/** Server calls the Schedule tab needs, injected for tests. */
export interface ScheduleDeps {
  getStatus(): Promise<ScheduleStatusOut>
  listRecords(): Promise<DeliveryRecordOut[]>
  getSchedule(): Promise<ScheduleOut>
  saveSchedule(body: ScheduleIn): Promise<ScheduleOut>
  previewSchedule(body: ScheduleIn): Promise<SchedulePreviewOut>
  listChannels(): Promise<ChannelListOut>
  saveChannel(channel: ChannelName, body: ChannelUpdateIn): Promise<ChannelOut>
  setChannelEnabled(channel: ChannelName, enabled: boolean): Promise<ChannelOut>
  deleteSecret(name: SecretName): Promise<void>
  testChannel(channel: ChannelName): Promise<ChannelTestOut>
  confirmChannel(channel: ChannelName, testId: number): Promise<ChannelOut>
  dryRun(): Promise<DryRunOut>
  setupScript(): Promise<SetupScriptOut>
}

/** A schedule call the API refused; the message is the server's reason. */
export class ScheduleRequestError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ScheduleRequestError'
    this.status = status
  }
}

/** The schedule form. `topic` is '' when there is none. */
export interface ScheduleDraft {
  enabled: boolean
  time: string
  timezone: string
  sources: string[]
  topic: string
}

export interface EmailDraft {
  host: string
  /** A number input hands back a number. */
  port: string | number
  tlsMode: string
  username: string
  sender: string
  recipient: string
  password: string
}

export interface WecomDraft {
  webhookUrl: string
}

export interface WhatsappDraft {
  sender: string
  templateId: string
  destination: string
  accountSid: string
  authToken: string
}

export interface ChannelDrafts {
  email: EmailDraft
  wecom: WecomDraft
  whatsapp: WhatsappDraft
}

export type ChannelAction = 'save' | 'enable' | 'test' | 'confirm' | 'delete'

export interface SchedulePreviewVm {
  nextDueAt: string | null
  /** A date the edit would still owe, if any. */
  owedDate: string | null
}

export interface DryRunVm {
  due: boolean
  reason: DryRunOut['reason']
  action: DryRunOut['action']
  nextDueAt: string | null
}

const PORT_MESSAGE = 'SMTP port must be from 1 to 65535'
const EMPTY_SCHEDULE: ScheduleDraft = {
  enabled: false,
  time: '',
  timezone: '',
  sources: [],
  topic: '',
}

function toScheduleDraft(schedule: ScheduleOut): ScheduleDraft {
  return {
    enabled: schedule.enabled,
    time: schedule.time,
    timezone: schedule.timezone,
    sources: [...schedule.sources],
    topic: schedule.topic ?? '',
  }
}

function scheduleBody(draft: ScheduleDraft): ScheduleIn {
  return {
    enabled: draft.enabled,
    time: draft.time,
    timezone: draft.timezone,
    sources: [...draft.sources],
    topic: draft.topic.trim() || null,
  }
}

/** A channel's form as saved. Secrets always start blank. */
function toChannelDraft<C extends ChannelName>(
  channel: C,
  settings: ChannelOut['settings'] = {},
): ChannelDrafts[C] {
  const drafts: ChannelDrafts = {
    email: {
      host: settings.host ?? '',
      port: settings.port == null ? '' : String(settings.port),
      tlsMode: settings.tls_mode ?? 'implicit',
      username: settings.username ?? '',
      sender: settings.sender ?? '',
      recipient: settings.recipient ?? '',
      password: '',
    },
    wecom: { webhookUrl: '' },
    whatsapp: {
      sender: settings.sender ?? '',
      templateId: settings.template_id ?? '',
      destination: settings.destination ?? '',
      accountSid: '',
      authToken: '',
    },
  }
  return drafts[channel]
}

function emptyChannelDrafts(): ChannelDrafts {
  return {
    email: toChannelDraft('email'),
    wecom: toChannelDraft('wecom'),
    whatsapp: toChannelDraft('whatsapp'),
  }
}

/** Drop blank values: an omitted setting is unset, an omitted secret is kept. */
function filled(values: Record<string, string>): ChannelUpdateIn {
  return Object.fromEntries(Object.entries(values).filter(([, value]) => value.trim() !== ''))
}

/**
 * What a form still needs before it is worth saving. A secret already saved counts as
 * present; `secretNeeded` says whether one can and must be typed.
 */
function missingFields(
  channel: ChannelName,
  drafts: ChannelDrafts,
  secretNeeded: (field: string) => boolean,
): string[] {
  const missing: string[] = []
  const require = (value: string | number, message: string) => {
    if (String(value).trim() === '') {
      missing.push(message)
    }
  }
  const requireSecret = (field: string, value: string, message: string) => {
    if (secretNeeded(field)) {
      require(value, message)
    }
  }
  if (channel === 'wecom') {
    requireSecret('webhookUrl', drafts.wecom.webhookUrl, 'Paste the group bot’s webhook URL.')
  } else if (channel === 'whatsapp') {
    const draft = drafts.whatsapp
    require(draft.destination, 'Enter the destination number.')
    require(draft.sender, 'Enter the sender number.')
    requireSecret('accountSid', draft.accountSid, 'Enter the Account SID.')
    requireSecret('authToken', draft.authToken, 'Enter the auth token.')
  } else {
    const draft = drafts.email
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(draft.recipient.trim())) {
      missing.push('Enter a recipient address, like name@example.com.')
    }
    require(draft.host, 'Enter the SMTP host.')
    require(draft.port, 'Enter the port as a number, like 465.')
    requireSecret('password', draft.password, 'Enter the SMTP password.')
  }
  return missing
}

/** The PUT body, or the message that says why the form cannot be sent. */
function channelBody(channel: ChannelName, drafts: ChannelDrafts): ChannelUpdateIn | string {
  if (channel === 'wecom') {
    return filled({ webhook_url: drafts.wecom.webhookUrl })
  }
  if (channel === 'whatsapp') {
    const draft = drafts.whatsapp
    return filled({
      sender: draft.sender,
      template_id: draft.templateId,
      destination: draft.destination,
      account_sid: draft.accountSid,
      auth_token: draft.authToken,
    })
  }
  const draft = drafts.email
  const body = filled({
    host: draft.host,
    tls_mode: draft.tlsMode,
    username: draft.username,
    sender: draft.sender,
    recipient: draft.recipient,
    password: draft.password,
  })
  const port = String(draft.port).trim()
  if (port !== '') {
    const value = Number(port)
    if (!Number.isInteger(value) || value < 1 || value > 65535) {
      return PORT_MESSAGE
    }
    body.port = value
  }
  return body
}

function reason(error: unknown, fallback: string): string {
  return error instanceof Error && error.message !== '' ? error.message : fallback
}

/** Schedule tab state. The drafts are what the forms edit; `vm` is what is saved. */
export function createScheduleController(deps: ScheduleDeps) {
  const state = reactive({
    loading: false,
    loadError: null as string | null,
    vm: null as ScheduleVm | null,

    scheduleDraft: { ...EMPTY_SCHEDULE } as ScheduleDraft,
    savedSchedule: { ...EMPTY_SCHEDULE } as ScheduleDraft,
    scheduleSaving: false,
    scheduleSaved: false,
    scheduleError: null as string | null,
    preview: null as SchedulePreviewVm | null,
    previewError: null as string | null,
    previewLoading: false,

    channelDrafts: emptyChannelDrafts(),
    savedChannels: emptyChannelDrafts(),
    channelErrors: {} as Partial<Record<ChannelName, string>>,
    channelSaved: {} as Partial<Record<ChannelName, boolean>>,
    testResults: {} as Partial<Record<ChannelName, TestResultVm>>,
    busy: {} as Partial<Record<ChannelName, ChannelAction>>,
    /** The pending test is one this tab has not seen, so it may be for another destination. */
    stalePendingTests: {} as Partial<Record<ChannelName, boolean>>,

    dryRunResult: null as DryRunVm | null,
    dryRunError: null as string | null,
    setupScript: null as SetupScriptVm | null,
    setupError: null as string | null,

    scheduleDirty: computed((): boolean => {
      return JSON.stringify(state.scheduleDraft) !== JSON.stringify(state.savedSchedule)
    }),
    channelDirty: computed((): Record<ChannelName, boolean> => {
      const dirty = (name: ChannelName) =>
        JSON.stringify(state.channelDrafts[name]) !== JSON.stringify(state.savedChannels[name])
      return { email: dirty('email'), wecom: dirty('wecom'), whatsapp: dirty('whatsapp') }
    }),
    /** Saving these edits cancels today's pending delivery for the channel. */
    destinationWarnings: computed((): Record<ChannelName, boolean> => {
      const draft = state.channelDrafts
      const before = state.savedChannels
      const webhook = state.vm?.channels
        .find((item) => item.channel === 'wecom')
        ?.secrets.some((secret) => secret.state !== 'unset')
      const changed = (old: string, next: string) => old !== '' && old !== next.trim()
      return {
        email: changed(before.email.recipient, draft.email.recipient),
        wecom: webhook === true && draft.wecom.webhookUrl.trim() !== '',
        whatsapp:
          before.whatsapp.destination !== '' &&
          (changed(before.whatsapp.destination, draft.whatsapp.destination) ||
            changed(before.whatsapp.sender, draft.whatsapp.sender) ||
            changed(before.whatsapp.templateId, draft.whatsapp.templateId)),
      }
    }),
  })

  // Only the newest answer of each kind is applied.
  let loadRun = 0
  let refreshRun = 0
  let previewRun = 0

  // WeCom's destination is write-only, so only the test id can show that it was swapped.
  let knownWecomTestId: number | null = null
  function knowWecomTest(testId: number | null): void {
    knownWecomTestId = testId
    delete state.stalePendingTests.wecom
  }
  const wecomTestId = (list: ChannelListOut | null) =>
    list?.channels.find((item) => item.channel === 'wecom')?.pending_test_id ?? null

  const canManage = () => state.vm !== null && !state.vm.readOnly && !state.loading

  // Saves still on their way, so a load never reads what they are about to replace.
  const saves = new Set<Promise<void>>()
  function tracked(save: Promise<void>): Promise<void> {
    saves.add(save)
    return save.finally(() => saves.delete(save))
  }

  async function fetchView() {
    const status = await deps.getStatus()
    const [records, channels] = await Promise.all([
      deps.listRecords(),
      status.can_manage ? deps.listChannels() : null,
    ])
    return { status, records, channels }
  }

  function resetChannelDraft(channel: ChannelName, settings: ChannelOut['settings']): void {
    Object.assign(state.channelDrafts, { [channel]: toChannelDraft(channel, settings) })
    Object.assign(state.savedChannels, { [channel]: toChannelDraft(channel, settings) })
  }

  /** Forget every typed secret; the other draft fields stay. */
  function clearSecretDrafts(): void {
    for (const name of CHANNEL_NAMES) {
      Object.assign(
        state.channelDrafts[name],
        Object.fromEntries(CHANNEL_SECRETS[name].map(({ field }) => [field, ''])),
      )
    }
  }

  /** Drop the preview, and any answer still on its way. */
  function clearPreview(): void {
    previewRun += 1
    state.preview = null
    state.previewError = null
    state.previewLoading = false
  }

  /** Load saved data into the view and reset every draft. */
  async function load(): Promise<void> {
    const run = ++loadRun
    clearSecretDrafts()
    clearPreview()
    refreshRun += 1
    state.loading = true
    state.loadError = null
    try {
      if (saves.size > 0) {
        await Promise.allSettled([...saves])
      }
      const view = await fetchView()
      const schedule = view.status.can_manage ? await deps.getSchedule() : null
      if (run !== loadRun) {
        return
      }
      // A save this load waited for may have failed its refresh in the meantime.
      state.loadError = null
      state.vm = toScheduleVm(view)
      knowWecomTest(wecomTestId(view.channels))
      state.scheduleDraft = schedule ? toScheduleDraft(schedule) : { ...EMPTY_SCHEDULE }
      state.savedSchedule = schedule ? toScheduleDraft(schedule) : { ...EMPTY_SCHEDULE }
      for (const name of CHANNEL_NAMES) {
        resetChannelDraft(
          name,
          view.channels?.channels.find((item) => item.channel === name)?.settings ?? {},
        )
      }
      state.scheduleSaved = false
      state.scheduleError = null
      state.channelErrors = {}
      state.channelSaved = {}
      state.testResults = {}
      state.dryRunResult = null
      state.dryRunError = null
      state.setupScript = null
      state.setupError = null
    } catch (error) {
      if (run === loadRun) {
        state.vm = null
        state.loadError = reason(error, 'Could not load the schedule.')
      }
    } finally {
      if (run === loadRun) {
        state.loading = false
      }
    }
  }

  /**
   * Take newly read settings. A dirty draft is not merged field by field, so a
   * host changed elsewhere cannot slip under a password already typed.
   */
  function adoptChannels(list: ChannelListOut): void {
    const dirty = state.channelDirty
    for (const name of CHANNEL_NAMES) {
      const settings = list.channels.find((item) => item.channel === name)?.settings ?? {}
      if (dirty[name]) {
        Object.assign(state.savedChannels, { [name]: toChannelDraft(name, settings) })
      } else {
        resetChannelDraft(name, settings)
      }
    }
  }

  /** Re-read status, records and channel states, leaving every dirty draft alone. */
  async function refresh(): Promise<void> {
    const run = ++refreshRun
    try {
      const view = await fetchView()
      if (run === refreshRun) {
        state.vm = toScheduleVm(view)
        state.loadError = null
        if (view.channels) {
          adoptChannels(view.channels)
          const testId = wecomTestId(view.channels)
          if (testId === null) {
            knowWecomTest(null)
          } else if (testId !== knownWecomTestId) {
            state.stalePendingTests.wecom = true
          }
        }
      }
    } catch (error) {
      if (run === refreshRun) {
        state.loadError = reason(error, 'Could not refresh the schedule.')
      }
    }
  }

  /** The next due time of the unsaved form. Writes nothing. */
  async function previewSchedule(): Promise<void> {
    if (!canManage()) {
      return
    }
    const run = ++previewRun
    state.preview = null
    state.previewError = null
    state.previewLoading = true
    try {
      const result = await deps.previewSchedule(scheduleBody(state.scheduleDraft))
      if (run === previewRun) {
        state.preview = { nextDueAt: result.next_due_at, owedDate: result.owed_date }
      }
    } catch (error) {
      if (run === previewRun) {
        state.previewError = reason(error, 'Could not preview the schedule.')
      }
    } finally {
      if (run === previewRun) {
        state.previewLoading = false
      }
    }
  }

  const saveSchedule = () => tracked(sendSchedule())

  async function sendSchedule(): Promise<void> {
    if (!canManage() || state.scheduleSaving) {
      return
    }
    state.scheduleSaving = true
    state.scheduleSaved = false
    state.scheduleError = null
    const sent = JSON.stringify(state.scheduleDraft)
    try {
      const saved = await deps.saveSchedule(scheduleBody(state.scheduleDraft))
      state.savedSchedule = toScheduleDraft(saved)
      // Anything typed while the save was in flight stays.
      if (JSON.stringify(state.scheduleDraft) === sent) {
        state.scheduleDraft = toScheduleDraft(saved)
      }
      state.scheduleSaved = true
      await refresh()
    } catch (error) {
      state.scheduleError = reason(error, 'Could not save the schedule.')
    } finally {
      state.scheduleSaving = false
    }
  }

  /**
   * Run one change to one channel. A refusal is shown on that channel, and the
   * channel is re-read either way because the server may have moved on.
   */
  async function change(
    channel: ChannelName,
    action: ChannelAction,
    fallback: string,
    call: () => Promise<void>,
  ): Promise<void> {
    if (state.busy[channel] !== undefined) {
      return
    }
    state.busy[channel] = action
    delete state.channelErrors[channel]
    delete state.channelSaved[channel]
    try {
      await call()
    } catch (error) {
      state.channelErrors[channel] = reason(error, fallback)
    }
    try {
      await refresh()
    } finally {
      delete state.busy[channel]
    }
  }

  const saveChannel = (channel: ChannelName) => tracked(sendChannel(channel))

  async function sendChannel(channel: ChannelName): Promise<void> {
    if (!canManage()) {
      return
    }
    const secrets = state.vm?.channels.find((row) => row.channel === channel)?.secrets ?? []
    // Without an encryption key the secret inputs are disabled, so none is asked for.
    const missing = missingFields(channel, state.channelDrafts, (field) =>
      secrets.some(
        (secret) =>
          state.vm?.secretKeyConfigured === true && secret.field === field && secret.state !== 'set',
      ),
    )
    const body = missing.length > 0 ? missing.join(' ') : channelBody(channel, state.channelDrafts)
    if (typeof body === 'string') {
      state.channelErrors[channel] = body
      delete state.channelSaved[channel]
      return
    }
    const sent: Record<string, unknown> = { ...state.channelDrafts[channel] }
    await change(channel, 'save', 'Could not save this channel.', async () => {
      const saved = await deps.saveChannel(channel, body)
      // A field still as submitted takes the saved value (blank for a secret);
      // one edited while the save was in flight stays.
      const next: Record<string, unknown> = { ...toChannelDraft(channel, saved.settings) }
      const unchanged = Object.entries(state.channelDrafts[channel]).filter(
        ([field, value]) => value === sent[field],
      )
      Object.assign(
        state.channelDrafts[channel],
        Object.fromEntries(unchanged.map(([field]) => [field, next[field]])),
      )
      Object.assign(state.savedChannels, { [channel]: toChannelDraft(channel, saved.settings) })
      // An earlier test no longer describes what is saved.
      delete state.testResults[channel]
      state.channelSaved[channel] = true
      // A save that leaves a test pending did not replace the destination.
      if (channel === 'wecom' && saved.pending_test_id == null) {
        knowWecomTest(null)
      }
    })
  }

  async function setChannelEnabled(channel: ChannelName, enabled: boolean): Promise<void> {
    if (!canManage()) {
      return
    }
    await change(channel, 'enable', 'Could not change this channel.', async () => {
      await deps.setChannelEnabled(channel, enabled)
    })
  }

  async function deleteSecret(channel: ChannelName, name: SecretName): Promise<void> {
    if (!canManage() || !CHANNEL_SECRETS[channel].some((secret) => secret.name === name)) {
      return
    }
    await change(channel, 'delete', 'Could not delete the saved secret.', async () => {
      await deps.deleteSecret(name)
      delete state.testResults[channel]
      if (channel === 'wecom') {
        knowWecomTest(null)
      }
    })
  }

  async function sendTest(channel: ChannelName): Promise<void> {
    if (!canManage()) {
      return
    }
    await change(channel, 'test', 'The test was not sent.', async () => {
      delete state.testResults[channel]
      const result = await deps.testChannel(channel)
      state.testResults[channel] = toTestResultVm(result)
      // Only an accepted test becomes the pending one; otherwise an older one still is.
      if (channel === 'wecom' && result.status === 'accepted') {
        knowWecomTest(result.test_id)
      }
    })
  }

  /** Confirm the accepted test this view shows, never a newer one from another tab. */
  async function confirmTest(channel: ChannelName): Promise<void> {
    if (!canManage()) {
      return
    }
    if (state.stalePendingTests[channel]) {
      state.channelErrors[channel] =
        'This channel changed in another tab. Send a new test before confirming.'
      delete state.channelSaved[channel]
      return
    }
    // The pending test is for the saved settings, not for what the form now shows.
    if (state.channelDirty[channel]) {
      state.channelErrors[channel] = 'Save your changes before confirming this test.'
      delete state.channelSaved[channel]
      return
    }
    const testId = state.vm?.channels.find((item) => item.channel === channel)?.pendingTestId
    if (testId == null) {
      state.channelErrors[channel] = 'Send a test first.'
      return
    }
    await change(channel, 'confirm', 'The test cannot be confirmed.', async () => {
      await deps.confirmChannel(channel, testId)
      delete state.testResults[channel]
      if (channel === 'wecom') {
        knowWecomTest(null)
      }
    })
  }

  async function runDryRun(): Promise<void> {
    if (!canManage()) {
      return
    }
    state.dryRunResult = null
    state.dryRunError = null
    try {
      const result = await deps.dryRun()
      state.dryRunResult = {
        due: result.due,
        reason: result.reason,
        action: result.action,
        nextDueAt: result.next_due_at,
      }
    } catch (error) {
      state.dryRunError = reason(error, 'Could not run the dry run.')
    }
  }

  async function generateSetupScript(): Promise<void> {
    if (!canManage()) {
      return
    }
    state.setupScript = null
    state.setupError = null
    try {
      state.setupScript = toSetupScriptVm(await deps.setupScript())
    } catch (error) {
      state.setupError = reason(error, 'Could not generate the setup script.')
    }
  }

  return Object.assign(state, {
    load,
    refresh,
    previewSchedule,
    saveSchedule,
    saveChannel,
    setChannelEnabled,
    deleteSecret,
    sendTest,
    confirmTest,
    runDryRun,
    generateSetupScript,
    clearSecretDrafts,
    clearPreview,
  })
}

interface ApiResult<T> {
  data?: T
  error?: unknown
  response?: { status: number }
}

/** The response body, or the server's reason as a ScheduleRequestError. */
function unwrap<T>(result: ApiResult<T>, fallback: string): T {
  if (result.data !== undefined && result.error === undefined) {
    return result.data
  }
  const detail = (result.error as { detail?: unknown } | undefined)?.detail
  throw new ScheduleRequestError(
    typeof detail === 'string' ? detail : fallback,
    result.response?.status ?? 0,
  )
}

/** Production dependencies wired to the generated client. */
export function defaultScheduleDeps(): ScheduleDeps {
  setupApiClient()
  return {
    async getStatus() {
      return unwrap(await getStatusApiV1ScheduleStatusGet(), 'Could not load the schedule status.')
    },
    async listRecords() {
      const result = await listRecordsApiV1ScheduleRecordsGet()
      return unwrap(result, 'Could not load the delivery history.').records
    },
    async getSchedule() {
      return unwrap(await getScheduleApiV1ScheduleGet(), 'Could not load the schedule.')
    },
    async saveSchedule(body) {
      return unwrap(await saveScheduleApiV1SchedulePut({ body }), 'Could not save the schedule.')
    },
    async previewSchedule(body) {
      return unwrap(
        await previewScheduleApiV1SchedulePreviewPost({ body }),
        'Could not preview the schedule.',
      )
    },
    async listChannels() {
      return unwrap(await listChannelsApiV1ScheduleChannelsGet(), 'Could not load the channels.')
    },
    async saveChannel(channel, body) {
      return unwrap(
        await saveChannelApiV1ScheduleChannelsChannelPut({ path: { channel }, body }),
        'Could not save this channel.',
      )
    },
    async setChannelEnabled(channel, enabled) {
      return unwrap(
        await setChannelEnabledApiV1ScheduleChannelsChannelEnabledPut({
          path: { channel },
          body: { enabled },
        }),
        'Could not change this channel.',
      )
    },
    async deleteSecret(name) {
      // 204 has no body, so only the status says whether it worked.
      const result = await deleteSecretApiV1ScheduleSecretsNameDelete({ path: { name } })
      if (result.error !== undefined) {
        unwrap({ error: result.error, response: result.response }, 'Could not delete the saved secret.')
      }
    },
    async testChannel(channel) {
      return unwrap(
        await testChannelApiV1ScheduleChannelsChannelTestPost({ path: { channel } }),
        'The test was not sent.',
      )
    },
    async confirmChannel(channel, testId) {
      return unwrap(
        await confirmChannelApiV1ScheduleChannelsChannelConfirmPost({
          path: { channel },
          body: { test_id: testId, enable: true },
        }),
        'The test cannot be confirmed.',
      )
    },
    async dryRun() {
      return unwrap(await getDryRunApiV1ScheduleDryRunGet(), 'Could not run the dry run.')
    },
    async setupScript() {
      return unwrap(
        await getSetupScriptApiV1ScheduleSetupScriptGet(),
        'Could not generate the setup script.',
      )
    },
  }
}

/** `toRefs` keeps every state field live in the Pinia setup store. */
export function toScheduleStore(controller: ReturnType<typeof createScheduleController>) {
  const {
    load,
    refresh,
    previewSchedule,
    saveSchedule,
    saveChannel,
    setChannelEnabled,
    deleteSecret,
    sendTest,
    confirmTest,
    runDryRun,
    generateSetupScript,
    clearSecretDrafts,
    clearPreview,
  } = controller
  return {
    ...toRefs(controller),
    load,
    refresh,
    previewSchedule,
    saveSchedule,
    saveChannel,
    setChannelEnabled,
    deleteSecret,
    sendTest,
    confirmTest,
    runDryRun,
    generateSetupScript,
    clearSecretDrafts,
    clearPreview,
  }
}

export const useScheduleStore = defineStore('schedule', () =>
  toScheduleStore(createScheduleController(defaultScheduleDeps())),
)
