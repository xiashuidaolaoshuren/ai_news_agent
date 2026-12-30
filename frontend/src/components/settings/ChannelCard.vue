<script setup lang="ts">
import { computed } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import type { ChannelAction } from '@/stores/schedule'
import { type ChannelName, type ChannelVm, formatWhen, type SecretVm, type TestResultVm } from '@/vm/schedule'

/** One channel's card. It holds no state: the Schedule panel owns the drafts and actions. */
const props = defineProps<{
  channel: ChannelVm
  /** The form values, keyed by field name. Secret fields are always blank here. */
  draft: Record<string, string | number>
  dirty: boolean
  destinationWarning: boolean
  error: string | null
  saved: boolean
  testResult: TestResultVm | null
  busy: ChannelAction | null
  readOnly: boolean
  secretKeyConfigured: boolean
  /** When the accepted test awaiting confirmation was sent, from its delivery record. */
  pendingTestAt: string | null
  /** The tab is reloading, so what the card shows is about to be replaced. */
  loading?: boolean
  /** The pending test was sent elsewhere, so it must not be confirmed here. */
  staleTest?: boolean
  /** The schedule's zone, so the accepted test time reads like the rest of the tab. */
  timezone?: string
}>()

const emit = defineEmits<{
  update: [field: string, value: string]
  save: []
  test: []
  confirm: []
  enable: []
  deleteSecret: [name: string]
}>()

interface FieldSpec {
  field: string
  label: string
  id: string
  type?: string
  placeholder?: string
  options?: [string, string][]
  inputmode?: 'numeric'
}

const FIELDS: Record<ChannelName, FieldSpec[]> = {
  email: [
    { field: 'recipient', label: 'Recipient address', id: 'email-recipient', type: 'email', placeholder: 'name@example.com' },
    { field: 'host', label: 'SMTP host', id: 'email-host', type: 'text', placeholder: 'smtp.example.com' },
    { field: 'port', label: 'Port', id: 'email-port', type: 'text', placeholder: '465', inputmode: 'numeric' },
    {
      field: 'tlsMode',
      label: 'Security',
      id: 'email-security',
      options: [
        ['implicit', 'Implicit TLS'],
        ['starttls', 'STARTTLS'],
      ],
    },
    { field: 'username', label: 'SMTP username', id: 'email-username', type: 'text', placeholder: 'digest-login' },
    { field: 'sender', label: 'Sender address', id: 'email-sender', type: 'email', placeholder: 'digest@example.com' },
  ],
  wecom: [],
  whatsapp: [
    { field: 'destination', label: 'Destination number', id: 'whatsapp-destination', type: 'tel', placeholder: '+1 555 0100' },
    { field: 'sender', label: 'Sender', id: 'whatsapp-sender', type: 'tel', placeholder: '+1 555 0199' },
    { field: 'templateId', label: 'Template ID', id: 'whatsapp-template', type: 'text', placeholder: 'HX…' },
  ],
}

const TITLE: Record<ChannelName, string> = {
  email: 'Email',
  wecom: 'WeCom group bot',
  whatsapp: 'WhatsApp',
}

const SUBTITLE: Record<ChannelName, string> = {
  email: 'Custom SMTP over TLS',
  wecom: 'WeChat group',
  whatsapp: 'Twilio · approved template only',
}

const SHORT: Record<ChannelName, string> = {
  email: 'email',
  wecom: 'WeCom',
  whatsapp: 'WhatsApp',
}

const ICON: Record<ChannelName, 'mail' | 'msg' | 'phone'> = {
  email: 'mail',
  wecom: 'msg',
  whatsapp: 'phone',
}

/** Secret field to its label and placeholder. */
const SECRET_COPY: Record<string, [string, string]> = {
  password: ['SMTP password', 'Enter a new password'],
  webhookUrl: ['Webhook URL', 'Paste a new webhook URL'],
  accountSid: ['Account SID', 'Enter a new Account SID'],
  authToken: ['Auth token', 'Enter a new auth token'],
}

/** Dot colour of the status chip, from the prototype's pills. */
const DOT: Record<ChannelVm['state'], string> = {
  not_configured: 'off',
  needs_test: 'warn',
  awaiting_confirmation: 'env',
  active: '',
  off: 'off',
  not_ready: 'warn',
  unreadable: 'err',
}

const SECRET_STATE: Record<SecretVm['state'], { dot: string; label: string }> = {
  set: { dot: '', label: 'Configured' },
  unset: { dot: 'off', label: 'Not configured' },
  unreadable: { dot: 'err', label: 'Unreadable' },
}

const channelName = computed(() => props.channel.channel)
const fields = computed(() => FIELDS[channelName.value])
const secrets = computed(() =>
  props.channel.secrets.map((secret) => ({
    ...secret,
    label: SECRET_COPY[secret.field]?.[0] ?? secret.field,
    placeholder: SECRET_COPY[secret.field]?.[1] ?? 'Enter a new value',
  })),
)
const unreadable = computed(() => secrets.value.filter((secret) => secret.state === 'unreadable'))
const anyBusy = computed(() => props.busy !== null || props.loading === true)

/** WhatsApp says "template" when it is not ready for that reason; other reasons are the server's own text. */
const templateNotReady = computed(() => {
  if (channelName.value !== 'whatsapp') {
    return false
  }
  return props.channel.reason === null || /template/i.test(props.channel.reason)
})

/** A saved channel that still cannot receive digests says what to do next. */
const savedCopy = computed(() => {
  if (props.channel.state === 'needs_test') {
    return 'Saved. Send a test before this channel receives digests.'
  }
  if (props.channel.state === 'not_ready' && templateNotReady.value) {
    return 'Saved. Add an approved template ID before this channel can receive digests.'
  }
  return 'Saved.'
})

const addCopy = computed(
  () =>
    `Add the destination and its ${channelName.value === 'whatsapp' ? 'secrets' : 'secret'}, then save. The channel needs a test before it receives digests.`,
)

const testFailed = computed(
  () =>
    props.testResult !== null &&
    ['failed', 'unknown', 'cancelled', 'skipped'].includes(props.testResult.status),
)

/** Accepted by the provider is not proof of receipt, so the copy never says delivered. */
const awaitingCopy = computed(() =>
  props.pendingTestAt === null
    ? 'Accepted by provider. Did you receive it?'
    : `Accepted by provider at ${formatWhen(props.pendingTestAt, props.timezone)}. Did you receive it?`,
)

function fieldValue(field: string): string {
  return String(props.draft[field] ?? '')
}

function onInput(field: string, event: Event): void {
  emit('update', field, (event.target as HTMLInputElement | HTMLSelectElement).value)
}
</script>

<template>
  <section
    :id="`ch-${channelName}`"
    class="section"
    :data-od-id="`channel-${channelName}`"
  >
    <div class="section-head">
      <span class="tile"><AppIcon :name="ICON[channelName]" /></span>
      <h3>{{ TITLE[channelName] }}</h3>
      <span class="sub">{{ SUBTITLE[channelName] }}</span>
      <span class="grow" />
      <span class="chip" :data-od-id="`channel-status-${channelName}`">
        <span class="dot" :class="DOT[channel.state]" />
        {{ channel.stateLabel }}
      </span>
    </div>

    <div class="set-body">
      <template v-if="!readOnly">
        <div v-if="fields.length" class="set-grid">
          <template v-for="spec in fields" :key="spec.field">
            <label v-if="spec.options" class="set-field">
              {{ spec.label }}
              <select
                :id="spec.id"
                class="input"
                :data-od-id="spec.id"
                :value="fieldValue(spec.field)"
                :disabled="anyBusy"
                @change="onInput(spec.field, $event)"
              >
                <option v-for="[value, text] in spec.options" :key="value" :value="value">
                  {{ text }}
                </option>
              </select>
            </label>
            <label v-else class="set-field">
              {{ spec.label }}
              <input
                :id="spec.id"
                class="input"
                :type="spec.type ?? 'text'"
                :inputmode="spec.inputmode"
                :placeholder="spec.placeholder"
                :value="fieldValue(spec.field)"
                :data-od-id="spec.id"
                :disabled="anyBusy"
                autocomplete="off"
                spellcheck="false"
                @input="onInput(spec.field, $event)"
              />
            </label>
          </template>
        </div>
        <p v-if="channelName === 'email'" class="help">
          Changing the server requires entering the password again.
        </p>
        <p v-if="channelName === 'wecom'" class="help">
          One group per webhook. The webhook URL is the destination, so it’s stored as a secret.
        </p>
        <p v-if="channelName === 'whatsapp'" class="help">
          Twilio sends the approved template only. There’s no free-form message.
        </p>
      </template>
      <p v-else class="help">Destination and secret values are hidden in this view.</p>

      <div
        v-if="destinationWarning"
        class="alert alert-warn"
        role="alert"
        data-od-id="destination-change-warning"
      >
        <AppIcon name="alert" />
        <p>
          Saving a new destination cancels any retry still pending today. The new destination
          needs a test before it receives digests.
        </p>
      </div>

      <p v-if="channel.state === 'not_configured'" class="help">{{ addCopy }}</p>

      <div
        v-if="channel.state === 'awaiting_confirmation'"
        class="alert alert-info stackable"
        :data-od-id="`test-awaiting-${channelName}`"
      >
        <AppIcon name="send" />
        <p>
          {{ awaitingCopy }}
          <span v-if="dirty && !readOnly" class="help">Save your changes before confirming this test.</span>
          <span v-if="staleTest && !readOnly" class="help">
            This channel changed in another tab. Send a new test before confirming.
          </span>
        </p>
        <span class="act sch-acts">
          <button
            type="button"
            class="btn btn-sm btn-primary"
            :data-od-id="`confirm-test-${channelName}`"
            :disabled="readOnly || channel.pendingTestId === null || anyBusy || dirty || staleTest"
            @click="emit('confirm')"
          >
            I received the test
          </button>
          <button
            type="button"
            class="link-btn"
            :data-od-id="`resend-test-${channelName}`"
            :disabled="readOnly || anyBusy"
            @click="emit('test')"
          >
            Send again
          </button>
        </span>
      </div>

      <p v-if="channel.state === 'active'" class="sch-ok">
        <AppIcon name="check" />Scheduled digests go here.
      </p>

      <p v-if="channel.state === 'off'" class="help">
        Turned off. Digests skip this channel until you turn it on.
      </p>

      <div
        v-if="channel.state === 'not_ready' && templateNotReady"
        class="alert alert-warn"
        role="alert"
        data-od-id="whatsapp-not-ready"
      >
        <AppIcon name="alert" />
        <p>
          <b>Needs an approved WhatsApp template.</b> Sandbox numbers can’t receive scheduled
          digests.
        </p>
      </div>
      <div
        v-else-if="channel.state === 'not_ready'"
        class="alert alert-warn"
        role="alert"
        :data-od-id="`channel-not-ready-${channelName}`"
      >
        <AppIcon name="alert" />
        <p>{{ channel.reason }}</p>
      </div>

      <div
        v-if="channel.state === 'unreadable'"
        class="alert alert-danger stackable"
        role="alert"
        :data-od-id="`channel-unreadable-${channelName}`"
      >
        <AppIcon name="alert" />
        <p>
          <b>The saved {{ unreadable.map((secret) => secret.label).join(' and ') }} can’t be decrypted.</b>
          Replace it or delete it. This channel is blocked.
          <template v-if="channelName === 'wecom' && !readOnly">
            Replacing or deleting it cancels any retry still pending today.
          </template>
        </p>
        <template v-if="!readOnly">
          <button
            v-for="secret in unreadable"
            :key="secret.name"
            type="button"
            class="btn btn-sm btn-cancel act"
            :data-od-id="`delete-secret-${channelName}`"
            :disabled="anyBusy"
            @click="emit('deleteSecret', secret.name)"
          >
            Delete saved {{ secret.label }}
          </button>
        </template>
      </div>

      <p
        v-if="!readOnly && !secretKeyConfigured && secrets.length"
        class="alert alert-info"
        :data-od-id="`channel-secrets-read-only-${channelName}`"
      >
        <AppIcon name="lock" />
        <b>Secrets are read-only.</b>
        No usable encryption key is available, so saved secrets can’t be replaced here.
      </p>
    </div>

    <template v-if="!readOnly">
      <div
        v-for="secret in secrets"
        :key="secret.name"
        class="key-row nobtn"
        :data-od-id="`secret-row-${channelName}-${secret.field}`"
      >
        <div class="key-name">
          <label :for="`sec-${channelName}-${secret.field}`">{{ secret.label }}</label>
          <span class="chip">
            <span class="dot" :class="SECRET_STATE[secret.state].dot" />
            {{ SECRET_STATE[secret.state].label }}
          </span>
        </div>
        <input
          :id="`sec-${channelName}-${secret.field}`"
          class="input"
          type="password"
          autocomplete="off"
          spellcheck="false"
          :placeholder="secret.placeholder"
          :value="fieldValue(secret.field)"
          :disabled="!secretKeyConfigured || anyBusy"
          @input="onInput(secret.field, $event)"
        />
      </div>
    </template>

    <div class="key-actions">
      <button
        type="button"
        class="btn"
        :data-od-id="`save-channel-${channelName}`"
        :disabled="readOnly || anyBusy"
        @click="emit('save')"
      >
        Save {{ SHORT[channelName] }} channel
      </button>
      <template v-if="channel.state === 'needs_test'">
        <button
          type="button"
          class="btn"
          :data-od-id="`send-test-${channelName}`"
          :disabled="readOnly || anyBusy"
          @click="emit('test')"
        >
          <AppIcon name="send" />Send test
        </button>
        <p class="help">Sends a fixed sample, not your digest.</p>
      </template>
      <button
        v-if="channel.state === 'off'"
        type="button"
        class="btn"
        :data-od-id="`enable-channel-${channelName}`"
        :disabled="readOnly || anyBusy"
        @click="emit('enable')"
      >
        Turn on
      </button>
      <p v-if="dirty && !readOnly" class="help dirty-note">Unsaved changes.</p>
      <p v-if="saved" class="help">{{ savedCopy }}</p>
      <p v-if="error" class="err-msg" role="alert">
        <AppIcon name="alert" />{{ error }}
      </p>
      <p v-if="testFailed && testResult" class="err-msg" role="alert">
        <AppIcon name="alert" />{{ testResult.statusLabel }}{{ testResult.error ? `: ${testResult.error}` : '.' }}
      </p>
    </div>
  </section>
</template>
