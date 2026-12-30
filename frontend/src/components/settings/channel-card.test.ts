import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ChannelCard from '@/components/settings/ChannelCard.vue'
import type { ChannelVm, DeliveryStatus, TestResultVm } from '@/vm/schedule'

const EMAIL_SETTINGS = {
  host: 'smtp.example.com',
  port: 465,
  tlsMode: 'implicit',
  username: 'digest-login',
  sender: 'digest@example.com',
  recipient: 'owner@example.com',
}

function channel(overrides: Partial<ChannelVm> = {}): ChannelVm {
  return {
    channel: 'email',
    label: 'Email',
    state: 'active',
    stateLabel: 'Active',
    enabled: true,
    confirmedAt: '2026-12-27T08:00:00Z',
    reason: null,
    settings: EMAIL_SETTINGS,
    secrets: [{ field: 'password', name: 'SMTP_PASSWORD', state: 'set' }],
    pendingTestId: null,
    ...overrides,
  }
}

function emailDraft(overrides: Record<string, string | number> = {}): Record<string, string | number> {
  return {
    host: 'smtp.example.com',
    port: '465',
    tlsMode: 'implicit',
    username: 'digest-login',
    sender: 'digest@example.com',
    recipient: 'owner@example.com',
    password: '',
    ...overrides,
  }
}

function props(overrides: Record<string, unknown> = {}) {
  return {
    channel: channel(),
    draft: emailDraft(),
    dirty: false,
    destinationWarning: false,
    error: null,
    saved: false,
    testResult: null,
    busy: null,
    readOnly: false,
    secretKeyConfigured: true,
    pendingTestAt: null,
    ...overrides,
  }
}

function mountCard(overrides: Record<string, unknown> = {}) {
  return mount(ChannelCard, { props: props(overrides) as never, attachTo: document.body })
}

describe('ChannelCard states', () => {
  it('shows not configured with the add-destination copy and a save button', () => {
    const wrapper = mountCard({
      channel: channel({
        state: 'not_configured',
        stateLabel: 'Not configured',
        enabled: false,
        confirmedAt: null,
        settings: {},
        secrets: [{ field: 'password', name: 'SMTP_PASSWORD', state: 'unset' }],
      }),
      draft: emailDraft({ host: '', recipient: '', sender: '', username: '', port: '' }),
    })

    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Not configured')
    expect(wrapper.text()).toContain('Add the destination and its secret, then save.')
    expect(wrapper.find('[data-od-id="save-channel-email"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="send-test-email"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('offers a fixed-sample test when the channel needs one', async () => {
    const wrapper = mountCard({
      channel: channel({ state: 'needs_test', stateLabel: 'Needs test', confirmedAt: null }),
    })

    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Needs test')
    expect(wrapper.text()).toContain('Sends a fixed sample, not your digest.')
    await wrapper.get('[data-od-id="send-test-email"]').trigger('click')
    expect(wrapper.emitted('test')).toHaveLength(1)
    wrapper.unmount()
  })

  it('awaits confirmation and emits confirm and resend', async () => {
    const wrapper = mountCard({
      channel: channel({
        state: 'awaiting_confirmation',
        stateLabel: 'Test sent – awaiting confirmation',
        pendingTestId: 7,
      }),
      pendingTestAt: '2026-12-27T13:02:00+08:00',
    })

    expect(wrapper.get('[data-od-id="test-awaiting-email"]').text()).toContain(
      'Accepted by provider at',
    )
    await wrapper.get('[data-od-id="confirm-test-email"]').trigger('click')
    await wrapper.get('[data-od-id="resend-test-email"]').trigger('click')
    expect(wrapper.emitted('confirm')).toHaveLength(1)
    expect(wrapper.emitted('test')).toHaveLength(1)
    wrapper.unmount()
  })

  it('disables confirm when no accepted test is pending', () => {
    const wrapper = mountCard({
      channel: channel({ state: 'awaiting_confirmation', stateLabel: 'Test sent – awaiting confirmation', pendingTestId: null }),
    })

    expect(wrapper.get('[data-od-id="confirm-test-email"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('blocks confirm but keeps resend when the test was replaced in another tab', () => {
    const wrapper = mountCard({
      channel: channel({
        channel: 'wecom',
        label: 'WeCom',
        state: 'awaiting_confirmation',
        stateLabel: 'Test sent – awaiting confirmation',
        pendingTestId: 8,
        secrets: [{ field: 'webhookUrl', name: 'WECOM_WEBHOOK_URL', state: 'set' }],
      }),
      draft: { webhookUrl: '' },
      staleTest: true,
    })

    expect(wrapper.get('[data-od-id="confirm-test-wecom"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="resend-test-wecom"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-od-id="test-awaiting-wecom"]').text()).toContain(
      'This channel changed in another tab. Send a new test before confirming.',
    )
    wrapper.unmount()
  })

  it('disables confirm while the channel is busy', () => {
    const wrapper = mountCard({
      channel: channel({ state: 'awaiting_confirmation', stateLabel: 'Test sent – awaiting confirmation', pendingTestId: 7 }),
      busy: 'save',
    })

    expect(wrapper.get('[data-od-id="confirm-test-email"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('shows active with no turn-on control', () => {
    const wrapper = mountCard()

    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Active')
    expect(wrapper.find('[data-od-id="enable-channel-email"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows off with a turn-on control that emits enable', async () => {
    const wrapper = mountCard({
      channel: channel({ state: 'off', stateLabel: 'Off', enabled: false }),
    })

    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Off')
    await wrapper.get('[data-od-id="enable-channel-email"]').trigger('click')
    expect(wrapper.emitted('enable')).toHaveLength(1)
    wrapper.unmount()
  })

  it('shows Not ready with the template copy for WhatsApp', () => {
    const wrapper = mountCard({
      channel: channel({
        channel: 'whatsapp',
        label: 'WhatsApp',
        state: 'not_ready',
        stateLabel: 'Not ready',
        reason: 'Add an approved template ID.',
        settings: { sender: '+15550199', destination: '+15550100' },
        secrets: [
          { field: 'accountSid', name: 'TWILIO_ACCOUNT_SID', state: 'set' },
          { field: 'authToken', name: 'TWILIO_AUTH_TOKEN', state: 'set' },
        ],
      }),
      draft: { sender: '+15550199', templateId: '', destination: '+15550100', accountSid: '', authToken: '' },
    })

    expect(wrapper.get('[data-od-id="channel-status-whatsapp"]').text()).toContain('Not ready')
    expect(wrapper.get('[data-od-id="whatsapp-not-ready"]').text()).toContain(
      'approved WhatsApp template',
    )
    wrapper.unmount()
  })

  it('shows the server reason for a not-ready channel that is not about the template', () => {
    const wrapper = mountCard({
      channel: channel({ state: 'not_ready', stateLabel: 'Not ready', reason: 'SMTP host is missing.' }),
    })

    expect(wrapper.text()).toContain('SMTP host is missing.')
    expect(wrapper.find('[data-od-id="whatsapp-not-ready"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('blocks an unreadable channel and offers to delete its secret', async () => {
    const wrapper = mountCard({
      channel: channel({
        state: 'unreadable',
        stateLabel: 'Unreadable secret',
        secrets: [{ field: 'password', name: 'SMTP_PASSWORD', state: 'unreadable' }],
      }),
    })

    const alert = wrapper.get('[data-od-id="channel-unreadable-email"]')
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.text()).toContain('This channel is blocked.')
    await wrapper.get('[data-od-id="delete-secret-email"]').trigger('click')
    expect(wrapper.emitted('deleteSecret')).toEqual([['SMTP_PASSWORD']])
    wrapper.unmount()
  })
})

describe('ChannelCard fields', () => {
  it('lists the SMTP username and sender with host, port, security and recipient', () => {
    const wrapper = mountCard()

    expect((wrapper.get('[data-od-id="email-username"]').element as HTMLInputElement).value).toBe(
      'digest-login',
    )
    expect((wrapper.get('[data-od-id="email-sender"]').element as HTMLInputElement).value).toBe(
      'digest@example.com',
    )
    expect(wrapper.find('[data-od-id="email-security"]').element.tagName).toBe('SELECT')
    expect(wrapper.find('[data-od-id="email-host"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="email-port"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="email-recipient"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('never prefills a secret input', () => {
    const wrapper = mountCard()

    expect((wrapper.get('#sec-email-password').element as HTMLInputElement).value).toBe('')
    expect(wrapper.get('#sec-email-password').attributes('type')).toBe('password')
    wrapper.unmount()
  })

  it('emits the field name and new value when a field changes', async () => {
    const wrapper = mountCard()

    await wrapper.get('[data-od-id="email-host"]').setValue('smtp2.example.com')

    expect(wrapper.emitted('update')).toEqual([['host', 'smtp2.example.com']])
    wrapper.unmount()
  })

  it('emits save when the save button is pressed', async () => {
    const wrapper = mountCard()

    await wrapper.get('[data-od-id="save-channel-email"]').trigger('click')

    expect(wrapper.emitted('save')).toHaveLength(1)
    wrapper.unmount()
  })

  it('shows the destination-change warning only when the card reports one', () => {
    const warned = mountCard({ destinationWarning: true })
    expect(warned.find('[data-od-id="destination-change-warning"]').exists()).toBe(true)
    warned.unmount()

    const clear = mountCard({ destinationWarning: false })
    expect(clear.find('[data-od-id="destination-change-warning"]').exists()).toBe(false)
    clear.unmount()
  })

  it('shows a failed test with the provider error', () => {
    const result: TestResultVm = {
      testId: 7,
      status: 'failed' satisfies DeliveryStatus,
      statusLabel: 'Failed',
      error: 'SMTP server refused the connection.',
    }
    const wrapper = mountCard({ testResult: result })

    expect(wrapper.text()).toContain('SMTP server refused the connection.')
    wrapper.unmount()
  })

  it('shows the card error as an alert', () => {
    const wrapper = mountCard({ error: 'Enter the SMTP host.' })

    expect(wrapper.get('[role="alert"]').text()).toContain('Enter the SMTP host.')
    wrapper.unmount()
  })

  it('disables secret inputs and explains it when no secret key is configured', () => {
    const wrapper = mountCard({ secretKeyConfigured: false })

    expect(wrapper.get('#sec-email-password').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Secrets are read-only.')
    wrapper.unmount()
  })

  it('takes a WeCom webhook as a secret and shows no destination field', () => {
    const wrapper = mountCard({
      channel: channel({
        channel: 'wecom',
        label: 'WeCom',
        state: 'not_configured',
        stateLabel: 'Not configured',
        settings: {},
        secrets: [{ field: 'webhookUrl', name: 'WECOM_WEBHOOK_URL', state: 'unset' }],
      }),
      draft: { webhookUrl: '' },
    })

    expect(wrapper.find('#sec-wecom-webhookUrl').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="email-host"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('takes WhatsApp destination, sender and template, with its two secrets', () => {
    const wrapper = mountCard({
      channel: channel({
        channel: 'whatsapp',
        label: 'WhatsApp',
        state: 'needs_test',
        stateLabel: 'Needs test',
        settings: { sender: '+15550199', templateId: 'HXexample0001', destination: '+15550100' },
        secrets: [
          { field: 'accountSid', name: 'TWILIO_ACCOUNT_SID', state: 'set' },
          { field: 'authToken', name: 'TWILIO_AUTH_TOKEN', state: 'set' },
        ],
      }),
      draft: { sender: '+15550199', templateId: 'HXexample0001', destination: '+15550100', accountSid: '', authToken: '' },
    })

    expect(wrapper.find('[data-od-id="whatsapp-destination"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="whatsapp-sender"]').exists()).toBe(true)
    expect(wrapper.find('[data-od-id="whatsapp-template"]').exists()).toBe(true)
    expect(wrapper.find('#sec-whatsapp-accountSid').exists()).toBe(true)
    expect(wrapper.find('#sec-whatsapp-authToken').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('ChannelCard while busy or unsaved', () => {
  it('disables every input and select while busy', () => {
    const wrapper = mountCard({ busy: 'save' })
    const controls = wrapper.findAll('input, select')

    expect(controls.length).toBeGreaterThan(0)
    for (const control of controls) {
      expect(control.attributes('disabled'), control.attributes('id')).toBeDefined()
    }
    wrapper.unmount()
  })

  it('blocks confirming a test while there are unsaved edits, and says why', () => {
    const wrapper = mountCard({
      channel: channel({ state: 'awaiting_confirmation', pendingTestId: 7 }),
      dirty: true,
    })

    expect(wrapper.get('[data-od-id="confirm-test-email"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="test-awaiting-email"]').text()).toContain(
      'Save your changes before confirming this test.',
    )
    wrapper.unmount()
  })
})

describe('ChannelCard warnings for assistive technology', () => {
  const role = (overrides: Record<string, unknown>, id: string) => {
    const wrapper = mountCard(overrides)
    const value = wrapper.get(`[data-od-id="${id}"]`).attributes('role')
    wrapper.unmount()
    return value
  }

  it('announces the destination change warning', () => {
    expect(role({ destinationWarning: true }, 'destination-change-warning')).toBe('alert')
  })

  it('announces the missing WhatsApp template', () => {
    const whatsapp = channel({ channel: 'whatsapp', state: 'not_ready', secrets: [] })

    expect(role({ channel: whatsapp }, 'whatsapp-not-ready')).toBe('alert')
  })

  it('announces why a channel is not ready', () => {
    const email = channel({ state: 'not_ready', reason: 'SMTP host is missing.' })

    expect(role({ channel: email }, 'channel-not-ready-email')).toBe('alert')
  })
})

describe('ChannelCard unreadable secret', () => {
  const warning = 'Replacing or deleting it cancels any retry still pending today.'
  const alertText = (name: 'email' | 'wecom') => {
    const secret =
      name === 'wecom'
        ? ({ field: 'webhookUrl', name: 'WECOM_WEBHOOK_URL', state: 'unreadable' } as const)
        : ({ field: 'password', name: 'SMTP_PASSWORD', state: 'unreadable' } as const)
    const wrapper = mountCard({
      channel: channel({ channel: name, state: 'unreadable', secrets: [secret] }),
    })
    const value = wrapper.get(`[data-od-id="channel-unreadable-${name}"]`).text()
    wrapper.unmount()
    return value
  }

  it('warns that WeCom loses today’s retry, and Email does not say so', () => {
    expect(alertText('wecom')).toContain(warning)
    expect(alertText('email')).not.toContain(warning)
  })
})

describe('ChannelCard remote view', () => {
  it('hides destination and secret values and disables every control', () => {
    const wrapper = mountCard({ readOnly: true, channel: channel({ state: 'off', stateLabel: 'Off', enabled: false }) })

    expect(wrapper.text()).not.toContain('smtp.example.com')
    expect(wrapper.text()).not.toContain('owner@example.com')
    expect(wrapper.find('[data-od-id="email-host"]').exists()).toBe(false)
    expect(wrapper.find('#sec-email-password').exists()).toBe(false)
    expect(wrapper.get('[data-od-id="save-channel-email"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="enable-channel-email"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="channel-status-email"]').text()).toContain('Off')
    wrapper.unmount()
  })
})

describe('ChannelCard zone', () => {
  it('shows the accepted test time in the schedule zone', () => {
    const wrapper = mountCard({
      channel: channel({ state: 'awaiting_confirmation', pendingTestId: 7 }),
      pendingTestAt: '2026-12-28T00:00:00Z',
      timezone: 'Asia/Shanghai',
    })

    expect(wrapper.text()).toContain('08:00')
    wrapper.unmount()
  })
})

describe('ChannelCard errors', () => {
  it('shows a rejected save beside its button', () => {
    const wrapper = mountCard({ error: 'Enter the SMTP host.' })

    expect(wrapper.get('.key-actions [role="alert"]').text()).toContain('Enter the SMTP host.')
    wrapper.unmount()
  })
})

describe('ChannelCard save note', () => {
  it.each([
    ['needs_test', {}, 'Saved. Send a test before this channel receives digests.'],
    [
      'not_ready',
      { channel: 'whatsapp', settings: {} },
      'Saved. Add an approved template ID before this channel can receive digests.',
    ],
    ['active', {}, 'Saved.'],
  ] as const)('says what comes next after saving a %s channel', (state, extra, copy) => {
    const wrapper = mountCard({ channel: channel({ state, ...extra }), saved: true })

    expect(wrapper.findAll('.key-actions .help').map((note) => note.text())).toContain(copy)
    wrapper.unmount()
  })
})
