import { describe, expect, it } from 'vitest'

import type {
  ChannelListOut,
  DeliveryRecordOut,
  ScheduleStatusOut,
} from '@/api/generated/types.gen'
import {
  DELIVERY_STATUS_LABELS,
  humanizeError,
  toScheduleVm,
  toSetupScriptVm,
  toTestResultVm,
} from '@/vm/schedule'

describe('toSetupScriptVm', () => {
  it('carries the script text and its file name', () => {
    expect(toSetupScriptVm({ script: 'Register-ScheduledTask', filename: 'setup.ps1' })).toEqual({
      script: 'Register-ScheduledTask',
      filename: 'setup.ps1',
    })
  })
})

const STATUS: ScheduleStatusOut = {
  can_manage: true,
  enabled: true,
  time: '08:00',
  timezone: 'Asia/Shanghai',
  next_due_at: '2026-12-29T00:00:00Z',
  last_checked_at: '2026-12-28T00:30:00Z',
  check_stale: false,
  last_run: {
    date: '2026-12-28',
    status: 'quiet',
    reason: null,
    scheduled_for: '2026-12-28T00:00:00Z',
    collected_at: '2026-12-28T00:01:00Z',
  },
  last_delivery: {
    date: '2026-12-27',
    channel: 'wecom',
    status: 'accepted',
    updated_at: '2026-12-27T00:02:00Z',
    error: null,
  },
  channels: [
    { channel: 'email', state: 'active', enabled: true, confirmed_at: '2026-12-01T00:00:00Z', reason: null },
    { channel: 'wecom', state: 'unreadable', enabled: false, confirmed_at: null, reason: null },
    { channel: 'whatsapp', state: 'not_ready', enabled: false, confirmed_at: null, reason: 'Template not approved' },
  ],
}

const CHANNELS: ChannelListOut = {
  secret_key_configured: true,
  secrets: {
    SMTP_PASSWORD: 'set',
    WECOM_WEBHOOK_URL: 'unreadable',
    TWILIO_ACCOUNT_SID: 'unset',
    TWILIO_AUTH_TOKEN: 'unset',
  },
  channels: [
    {
      ...STATUS.channels[0]!,
      settings: {
        host: 'smtp.example.com',
        port: 465,
        tls_mode: 'implicit',
        username: 'me',
        sender: 'me@example.com',
        recipient: 'you@example.com',
      },
      pending_test_id: null,
    },
    { ...STATUS.channels[1]!, settings: {}, pending_test_id: null },
    { ...STATUS.channels[2]!, settings: {}, pending_test_id: 7 },
  ],
}

function record(overrides: Partial<DeliveryRecordOut>): DeliveryRecordOut {
  return {
    id: 1,
    kind: 'scheduled',
    date: '2026-12-28',
    channel: 'email',
    status: 'accepted',
    attempts: 1,
    created_at: '2026-12-28T00:01:00Z',
    updated_at: '2026-12-28T00:02:00Z',
    last_attempt_at: '2026-12-28T00:02:00Z',
    next_attempt_at: null,
    error: null,
    ...overrides,
  }
}

describe('toScheduleVm', () => {
  it('keeps the last check and the last delivery outcome separate', () => {
    const vm = toScheduleVm({ status: { ...STATUS, check_stale: true }, records: [], channels: CHANNELS })

    expect(vm.lastCheck).toEqual({ at: '2026-12-28T00:30:00Z', stale: true })
    expect(vm.lastDelivery).toMatchObject({
      channel: 'wecom',
      channelLabel: 'WeCom',
      statusLabel: 'Accepted by provider',
      updatedAt: '2026-12-27T00:02:00Z',
    })
    expect(vm.lastRun).toMatchObject({ date: '2026-12-28', statusLabel: 'No eligible results' })
  })

  it('gives every delivery status its own label and never says delivered', () => {
    const labels = Object.values(DELIVERY_STATUS_LABELS)

    expect(Object.keys(DELIVERY_STATUS_LABELS).sort()).toEqual(
      ['accepted', 'cancelled', 'failed', 'pending', 'retryable', 'skipped', 'submitting', 'unknown'],
    )
    expect(new Set(labels).size).toBe(labels.length)
    expect(DELIVERY_STATUS_LABELS.accepted).toBe('Accepted by provider')
    expect(labels.join(' ')).not.toMatch(/delivered/i)
  })

  it('maps delivery records, including test records', () => {
    const vm = toScheduleVm({
      status: STATUS,
      records: [record({ id: 4, kind: 'test', date: null, status: 'unknown', error: 'timed out' })],
      channels: CHANNELS,
    })

    expect(vm.records).toEqual([
      expect.objectContaining({
        id: 4,
        kind: 'test',
        date: null,
        channelLabel: 'Email',
        statusLabel: 'Unknown',
        attempts: 1,
        error: 'timed out',
      }),
    ])
  })

  it('shows only whether each secret is set', () => {
    const vm = toScheduleVm({ status: STATUS, records: [], channels: CHANNELS })

    expect(vm.secretKeyConfigured).toBe(true)
    expect(vm.channels.map((channel) => channel.secrets)).toEqual([
      [{ field: 'password', name: 'SMTP_PASSWORD', state: 'set' }],
      [{ field: 'webhookUrl', name: 'WECOM_WEBHOOK_URL', state: 'unreadable' }],
      [
        { field: 'accountSid', name: 'TWILIO_ACCOUNT_SID', state: 'unset' },
        { field: 'authToken', name: 'TWILIO_AUTH_TOKEN', state: 'unset' },
      ],
    ])
  })

  it('labels each channel state and carries the reason and pending test', () => {
    const vm = toScheduleVm({ status: STATUS, records: [], channels: CHANNELS })

    expect(vm.channels.map((channel) => channel.stateLabel)).toEqual([
      'Active',
      'Unreadable secret',
      'Not ready',
    ])
    expect(vm.channels[2]).toMatchObject({ reason: 'Template not approved', pendingTestId: 7 })
    expect(vm.channels[0]!.settings).toMatchObject({ recipient: 'you@example.com', port: 465, tlsMode: 'implicit' })
  })

  it('is read-only for a remote client, with no destinations or secrets', () => {
    const vm = toScheduleVm({
      status: { ...STATUS, can_manage: false },
      records: [],
      channels: CHANNELS,
    })

    expect(vm.readOnly).toBe(true)
    expect(vm.channels.map((channel) => channel.channel)).toEqual(['email', 'wecom', 'whatsapp'])
    for (const channel of vm.channels) {
      expect(channel.settings).toEqual({})
      expect(channel.secrets).toEqual([])
      expect(channel.pendingTestId).toBeNull()
    }
    expect(JSON.stringify(vm)).not.toContain('you@example.com')
  })
})

describe('delivery error copy', () => {
  it('says in plain words what a stored error code means', () => {
    expect(humanizeError('destination_changed')).toBe('The destination changed, so this was not sent.')
    expect(humanizeError('unknown_outcome')).toBe('The provider did not confirm whether it accepted this.')
    expect(humanizeError('attempts_exhausted')).toBe('All delivery attempts failed.')
  })

  it('passes through a provider message it does not know, and nothing when there is none', () => {
    expect(humanizeError('SMTP connection was refused')).toBe('SMTP connection was refused')
    expect(humanizeError(null)).toBeNull()
  })

  it('applies the same copy to a test result', () => {
    const result = toTestResultVm({
      channel: 'email',
      status: 'cancelled',
      error: 'destination_changed',
      test_id: 3,
    } as Parameters<typeof toTestResultVm>[0])

    expect(result.error).toBe('The destination changed, so this was not sent.')
  })
})
