import type {
  ChannelListOut,
  ChannelOut,
  ChannelStatusOut,
  ChannelTestOut,
  DeliveryRecordOut,
  LastRunOut,
  ScheduleStatusOut,
  SetupScriptOut,
} from '@/api/generated/types.gen'

export type ChannelName = ChannelStatusOut['channel']
export type ChannelState = ChannelStatusOut['state']
export type DeliveryStatus = DeliveryRecordOut['status']
export type SecretState = ChannelListOut['secrets'][string]
export type ScheduledRunStatus = LastRunOut['status']

export const CHANNEL_NAMES: readonly ChannelName[] = ['email', 'wecom', 'whatsapp']

export const CHANNEL_LABELS: Record<ChannelName, string> = {
  email: 'Email',
  wecom: 'WeCom',
  whatsapp: 'WhatsApp',
}

/** Acceptance by the provider is not proof of receipt, so nothing says "delivered". */
export const DELIVERY_STATUS_LABELS: Record<DeliveryStatus, string> = {
  pending: 'Pending',
  submitting: 'Sending',
  accepted: 'Accepted by provider',
  retryable: 'Retry pending',
  failed: 'Failed',
  unknown: 'Unknown',
  cancelled: 'Cancelled',
  skipped: 'Skipped',
}

export const CHANNEL_STATE_LABELS: Record<ChannelState, string> = {
  not_configured: 'Not configured',
  needs_test: 'Needs test',
  awaiting_confirmation: 'Test sent – awaiting confirmation',
  active: 'Active',
  off: 'Off',
  not_ready: 'Not ready',
  unreadable: 'Unreadable secret',
}

export const RUN_STATUS_LABELS: Record<ScheduledRunStatus, string> = {
  pending: 'Pending',
  generating: 'Generating',
  generated: 'Generated',
  quiet: 'No eligible results',
  failed: 'Failed',
  missed: 'Missed',
}

/** Draft fields that hold a secret, per channel, with the credential name each writes. */
export const CHANNEL_SECRETS = {
  email: [{ field: 'password', name: 'SMTP_PASSWORD' }],
  wecom: [{ field: 'webhookUrl', name: 'WECOM_WEBHOOK_URL' }],
  whatsapp: [
    { field: 'accountSid', name: 'TWILIO_ACCOUNT_SID' },
    { field: 'authToken', name: 'TWILIO_AUTH_TOKEN' },
  ],
} as const satisfies Record<ChannelName, readonly { field: string; name: string }[]>

export type SecretName = (typeof CHANNEL_SECRETS)[ChannelName][number]['name']

/** Only whether a secret is set; its value never reaches the client. */
export interface SecretVm {
  field: (typeof CHANNEL_SECRETS)[ChannelName][number]['field']
  name: SecretName
  state: SecretState
}

/** Saved non-secret settings. Only the fields of the channel are present. */
export interface ChannelSettingsVm {
  host?: string
  port?: number
  tlsMode?: string
  username?: string
  sender?: string
  recipient?: string
  templateId?: string
  destination?: string
}

export interface ChannelVm {
  channel: ChannelName
  label: string
  state: ChannelState
  stateLabel: string
  enabled: boolean
  confirmedAt: string | null
  reason: string | null
  /** Empty for a read-only client. */
  settings: ChannelSettingsVm
  /** Empty for a read-only client. */
  secrets: SecretVm[]
  /** The accepted test awaiting the owner's confirmation. */
  pendingTestId: number | null
}

export interface DeliveryRecordVm {
  id: number
  kind: DeliveryRecordOut['kind']
  date: string | null
  channel: ChannelName
  channelLabel: string
  status: DeliveryStatus
  statusLabel: string
  attempts: number
  createdAt: string
  updatedAt: string
  lastAttemptAt: string | null
  nextAttemptAt: string | null
  error: string | null
}

export interface LastRunVm {
  date: string
  status: ScheduledRunStatus
  statusLabel: string
  reason: string | null
  scheduledFor: string | null
  collectedAt: string | null
}

export interface LastDeliveryVm {
  date: string | null
  channel: ChannelName
  channelLabel: string
  status: DeliveryStatus
  statusLabel: string
  updatedAt: string
  error: string | null
}

export interface ScheduleVm {
  /** A remote client sees redacted status only and can change nothing. */
  readOnly: boolean
  enabled: boolean
  time: string
  timezone: string
  nextDueAt: string | null
  /** When the check last ran, whatever it did. */
  lastCheck: { at: string | null; stale: boolean }
  lastRun: LastRunVm | null
  /** The newest finished delivery, which says nothing about the last check. */
  lastDelivery: LastDeliveryVm | null
  /** False means the server cannot save secrets; also false for a read-only client. */
  secretKeyConfigured: boolean
  channels: ChannelVm[]
  records: DeliveryRecordVm[]
}

export interface ScheduleVmInput {
  status: ScheduleStatusOut
  records: DeliveryRecordOut[]
  /** Null for a read-only client, which may not read channel settings. */
  channels: ChannelListOut | null
}

export interface TestResultVm {
  testId: number
  status: DeliveryStatus
  statusLabel: string
  error: string | null
}

export function toTestResultVm(result: ChannelTestOut): TestResultVm {
  return {
    testId: result.test_id,
    status: result.status,
    statusLabel: DELIVERY_STATUS_LABELS[result.status],
    error: humanizeError(result.error),
  }
}

/** The stored codes the server writes into a record, in the owner's words. */
const ERROR_COPY: Record<string, string> = {
  destination_changed: 'The destination changed, so this was not sent.',
  interrupted_submission: 'The app stopped while sending, so the outcome is unknown.',
  unknown_outcome: 'The provider did not confirm whether it accepted this.',
  retry_window_closed: 'The retry window closed before it could be sent.',
  attempts_exhausted: 'All delivery attempts failed.',
  render_failed: 'The digest could not be formatted for this channel.',
  invalid_config: 'The channel settings are invalid.',
  not_ready: 'The channel is not ready.',
  channel_exception: 'The channel raised an unexpected error.',
}

/** Plain words for a stored delivery error code; text the server wrote passes through. */
export function humanizeError(error: string | null): string | null {
  if (error === null) {
    return null
  }
  return ERROR_COPY[error] ?? error
}

/** A date in a zone (the schedule's, when given), or the raw text when the value is not a date. */
export function formatWhen(iso: string, zone?: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) {
    return iso
  }
  try {
    return new Intl.DateTimeFormat('en-GB', {
      dateStyle: 'medium',
      timeStyle: 'short',
      timeZone: zone,
    }).format(date)
  } catch {
    return new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short' }).format(date)
  }
}

/**
 * `Dec 28 · 08:01` for a history row, in the schedule's zone. A scheduled delivery keeps its
 * scheduled day; the clock is added only when the delivery fell on that day in the zone.
 */
export function formatRecordWhen(
  record: { date: string | null; createdAt: string },
  zone?: string,
): string {
  const created = new Date(record.createdAt)
  if (Number.isNaN(created.getTime())) {
    return record.date ?? record.createdAt
  }
  const format = (date: Date, options: Intl.DateTimeFormatOptions, timeZone = zone): string => {
    try {
      return new Intl.DateTimeFormat('en-US', { ...options, timeZone }).format(date)
    } catch {
      return new Intl.DateTimeFormat('en-US', options).format(date)
    }
  }
  const day: Intl.DateTimeFormatOptions = { month: 'short', day: 'numeric' }
  const createdDay = format(created, day)
  // A bare date is midnight UTC, so it is read back in UTC to keep its day.
  const recordDay = record.date === null ? createdDay : format(new Date(record.date), day, 'UTC')
  if (recordDay !== createdDay) {
    return recordDay
  }
  const time = format(created, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
  return `${recordDay} · ${time}`
}

export interface SetupScriptVm {
  script: string
  filename: string
}

export function toSetupScriptVm(out: SetupScriptOut): SetupScriptVm {
  return { script: out.script, filename: out.filename }
}

function toSettingsVm(settings: ChannelOut['settings']): ChannelSettingsVm {
  const mapped = {
    host: settings.host,
    port: settings.port,
    tlsMode: settings.tls_mode,
    username: settings.username,
    sender: settings.sender,
    recipient: settings.recipient,
    templateId: settings.template_id,
    destination: settings.destination,
  }
  return Object.fromEntries(
    Object.entries(mapped).filter(([, value]) => value !== null && value !== undefined),
  ) as ChannelSettingsVm
}

function toChannelVm(
  status: ChannelStatusOut,
  full: ChannelOut | undefined,
  secrets: ChannelListOut['secrets'] | undefined,
): ChannelVm {
  // The channel list is read after a change, so it wins over the status row.
  const row = full ?? status
  return {
    channel: row.channel,
    label: CHANNEL_LABELS[row.channel],
    state: row.state,
    stateLabel: CHANNEL_STATE_LABELS[row.state],
    enabled: row.enabled,
    confirmedAt: row.confirmed_at,
    reason: row.reason,
    settings: full ? toSettingsVm(full.settings) : {},
    secrets: secrets
      ? CHANNEL_SECRETS[row.channel].map((secret) => ({
          ...secret,
          state: secrets[secret.name] ?? 'unset',
        }))
      : [],
    pendingTestId: full?.pending_test_id ?? null,
  }
}

function toRecordVm(record: DeliveryRecordOut): DeliveryRecordVm {
  return {
    id: record.id,
    kind: record.kind,
    date: record.date,
    channel: record.channel,
    channelLabel: CHANNEL_LABELS[record.channel],
    status: record.status,
    statusLabel: DELIVERY_STATUS_LABELS[record.status],
    attempts: record.attempts,
    createdAt: record.created_at,
    updatedAt: record.updated_at,
    lastAttemptAt: record.last_attempt_at,
    nextAttemptAt: record.next_attempt_at,
    error: humanizeError(record.error),
  }
}

/** Project the schedule status, delivery records and channels for the Schedule tab. */
export function toScheduleVm({ status, records, channels }: ScheduleVmInput): ScheduleVm {
  const readOnly = !status.can_manage
  const list = readOnly ? null : channels
  const run = status.last_run
  const delivery = status.last_delivery
  return {
    readOnly,
    enabled: status.enabled,
    time: status.time,
    timezone: status.timezone,
    nextDueAt: status.next_due_at,
    lastCheck: { at: status.last_checked_at, stale: status.check_stale },
    lastRun: run && {
      date: run.date,
      status: run.status,
      statusLabel: RUN_STATUS_LABELS[run.status],
      reason: run.reason,
      scheduledFor: run.scheduled_for,
      collectedAt: run.collected_at,
    },
    lastDelivery: delivery && {
      date: delivery.date,
      channel: delivery.channel,
      channelLabel: CHANNEL_LABELS[delivery.channel],
      status: delivery.status,
      statusLabel: DELIVERY_STATUS_LABELS[delivery.status],
      updatedAt: delivery.updated_at,
      error: humanizeError(delivery.error),
    },
    secretKeyConfigured: list?.secret_key_configured ?? false,
    channels: status.channels.map((row) =>
      toChannelVm(
        row,
        list?.channels.find((item) => item.channel === row.channel),
        list?.secrets,
      ),
    ),
    records: records.map(toRecordVm),
  }
}
