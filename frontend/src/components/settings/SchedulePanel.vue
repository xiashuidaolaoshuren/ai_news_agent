<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, useTemplateRef, watch } from 'vue'

import ChannelCard from '@/components/settings/ChannelCard.vue'
import SourceLogo from '@/components/thread/SourceLogo.vue'
import AppIcon from '@/components/ui/AppIcon.vue'
import { useScheduleStore } from '@/stores/schedule'
import type { EntryKind } from '@/vm'
import {
  CHANNEL_LABELS,
  type ChannelName,
  type DeliveryStatus,
  formatRecordWhen,
  formatWhen,
} from '@/vm/schedule'

/** The Schedule tab. The store owns the data; this panel shows it and turns clicks into store calls. */
const props = defineProps<{
  /** The global Juya profile is "Juya all", so a scheduled run caps Juya at 20 stories. */
  juyaAll: boolean
}>()

const store = useScheduleStore()
const vm = computed(() => store.vm)
const readOnly = computed(() => store.vm?.readOnly === true)
const channels = computed(() => store.vm?.channels ?? [])
/** No edit can be made: the client is remote, or a reload is about to replace the form. */
const locked = computed(() => readOnly.value || store.loading)

const TIME_PATTERN = /^([01]\d|2[0-3]):[0-5]\d$/
const OFF_COPY = 'Scheduled digests are off. Nothing will be collected or sent.'
/** The composer's order, so the same sources read the same in both places. */
const SOURCE_OPTIONS: [EntryKind, string][] = [
  ['juya', 'Juya'],
  ['huggingface', 'Hugging Face'],
  ['openrouter', 'OpenRouter'],
  ['github', 'GitHub'],
  ['zhihu', 'Zhihu'],
]
const FALLBACK_ZONES = [
  'Asia/Shanghai',
  'Asia/Singapore',
  'Asia/Tokyo',
  'Asia/Kolkata',
  'Europe/London',
  'Europe/Berlin',
  'America/New_York',
  'America/Los_Angeles',
  'Australia/Sydney',
  'UTC',
]
const RESULT_TONE: Record<DeliveryStatus, string> = {
  accepted: 'ok',
  retryable: 'warn',
  failed: 'danger',
  unknown: 'warn',
  cancelled: 'neutral',
  skipped: 'neutral',
  pending: 'neutral',
  submitting: 'neutral',
}
const RESULT_ICON: Record<DeliveryStatus, 'check' | 'refresh' | 'alert' | 'info' | 'ban' | 'clock' | 'load'> = {
  accepted: 'check',
  retryable: 'refresh',
  failed: 'alert',
  unknown: 'info',
  cancelled: 'ban',
  skipped: 'ban',
  pending: 'clock',
  submitting: 'load',
}


function supportedZones(): string[] {
  const intl = Intl as unknown as { supportedValuesOf?: (key: string) => string[] }
  try {
    const zones = intl.supportedValuesOf?.('timeZone')
    if (zones !== undefined && zones.length > 0) {
      return zones
    }
  } catch {
    // Older engines have no list; the fallback below still lets the owner choose a zone.
  }
  return FALLBACK_ZONES
}

/** Every supported zone, plus the saved one and UTC, which may be missing from the list. */
const zoneOptions = computed(() => {
  const saved = [store.scheduleDraft.timezone, store.vm?.timezone, 'UTC']
  const extra = saved.filter((zone): zone is string => typeof zone === 'string' && zone !== '')
  return [...new Set([...supportedZones(), ...extra])]
})

const attempted = ref(false)
const announcement = ref('')
const setupSection = useTemplateRef<HTMLElement>('setup')
const generateButton = useTemplateRef<HTMLButtonElement>('generate')

const formEnabled = computed(() =>
  readOnly.value ? store.vm?.enabled === true : store.scheduleDraft.enabled,
)
const enabledAria = computed<'true' | 'false'>(() => (formEnabled.value ? 'true' : 'false'))
const formTime = computed(() =>
  readOnly.value ? (store.vm?.time ?? '') : store.scheduleDraft.time,
)
const formTimezone = computed(() =>
  readOnly.value ? (store.vm?.timezone ?? '') : store.scheduleDraft.timezone,
)

const timeError = computed(() =>
  attempted.value && !readOnly.value && !TIME_PATTERN.test(store.scheduleDraft.time)
    ? 'Enter a time as HH:MM, like 08:00.'
    : '',
)
/** Checks run every 15 minutes, so a later time gets none before its date ends at midnight. */
const lateTime = computed(
  () => TIME_PATTERN.test(formTime.value) && formTime.value > '23:45',
)
const sourceError = computed(() =>
  attempted.value && !readOnly.value && store.scheduleDraft.sources.length === 0
    ? 'Choose at least one source.'
    : '',
)
const showCap = computed(
  () =>
    props.juyaAll && !readOnly.value && store.scheduleDraft.sources.includes('juya'),
)

/** The next due time for the form as it is now, or for the saved schedule when remote. */
const nextDueText = computed((): string => {
  if (store.vm === null) {
    return ''
  }
  if (readOnly.value) {
    if (!store.vm.enabled) {
      return OFF_COPY
    }
    return store.vm.nextDueAt
      ? `Next digest: ${formatWhen(store.vm.nextDueAt, store.vm.timezone)} (${store.vm.timezone})`
      : 'Next digest: not scheduled yet.'
  }
  if (!store.scheduleDraft.enabled) {
    return OFF_COPY
  }
  if (!TIME_PATTERN.test(store.scheduleDraft.time)) {
    return 'Choose a time to see the next digest.'
  }
  if (store.scheduleDraft.sources.length === 0) {
    return 'Choose at least one source to see the next digest.'
  }
  if (store.previewError !== null) {
    return store.previewError
  }
  if (store.preview === null) {
    return 'Checking the next digest…'
  }
  const next = store.preview.nextDueAt
  return next
    ? `Next digest: ${formatWhen(next, store.scheduleDraft.timezone)} (${store.scheduleDraft.timezone})`
    : 'Next digest: not scheduled yet.'
})

const owedText = computed(() =>
  !readOnly.value && store.scheduleDraft.enabled && store.preview?.owedDate
    ? `The ${store.preview.owedDate} digest is already due. Saving does not cancel it; the next check still catches it up.`
    : '',
)

/**
 * The preview only asks the server about a form it could accept; a remote client never asks.
 * Clearing instead leaves Save usable, to turn the schedule off or to show what is missing.
 */
function requestPreview(): void {
  if (readOnly.value) {
    return
  }
  const draft = store.scheduleDraft
  if (!draft.enabled || !TIME_PATTERN.test(draft.time) || draft.sources.length === 0) {
    store.clearPreview()
    return
  }
  void store.previewSchedule()
}

// The getter returns a new array each time, so a reload with equal values still asks again.
watch(
  () => [
    store.scheduleDraft.enabled,
    store.scheduleDraft.time,
    store.scheduleDraft.timezone,
    store.scheduleDraft.sources.join(),
  ],
  requestPreview,
  { immediate: true },
)

const lastCheckText = computed(() => {
  const check = store.vm?.lastCheck.at
  return check ? formatWhen(check, store.vm?.timezone) : 'Not checked yet'
})

const lastRunText = computed(() => {
  const run = store.vm?.lastRun
  return run ? `${run.date} · ${run.statusLabel}` : 'No scheduled run yet'
})

const dryRunText = computed((): string => {
  if (store.dryRunError !== null) {
    return store.dryRunError
  }
  const result = store.dryRunResult
  if (result === null) {
    return ''
  }
  const off = result.reason === 'disabled' || result.reason === 'no_schedule'
  const next = off
    ? 'Scheduled digests are off.'
    : result.nextDueAt
      ? `Next digest ${formatWhen(result.nextDueAt, store.vm?.timezone)}.`
      : ''
  return `Due: ${result.due ? 'yes' : 'no'}. ${next} Nothing was collected or sent.`.replace(/\s+/g, ' ').trim()
})

/** The accepted test awaiting confirmation was sent at its delivery record's time, when it is in the list. */
function pendingTestAt(name: ChannelName): string | null {
  const id = channels.value.find((item) => item.channel === name)?.pendingTestId
  if (id === null || id === undefined) {
    return null
  }
  const record = store.vm?.records.find((item) => item.id === id)
  return record ? (record.lastAttemptAt ?? record.createdAt) : null
}

function draftOf(name: ChannelName): Record<string, string | number> {
  return store.channelDrafts[name] as unknown as Record<string, string | number>
}

function setDraft(name: ChannelName, field: string, value: string): void {
  Object.assign(store.channelDrafts[name], { [field]: value })
}

function toggleSource(key: string, on: boolean): void {
  const rest = store.scheduleDraft.sources.filter((item) => item !== key)
  store.scheduleDraft.sources = on ? [...rest, key] : rest
}

/** Every outcome is announced once, through the panel's single status region. */
async function announce(message: string): Promise<void> {
  announcement.value = ''
  await nextTick()
  announcement.value = message
}

async function onSaveSchedule(): Promise<void> {
  attempted.value = true
  const problem = timeError.value || sourceError.value
  if (problem !== '') {
    await announce(problem)
    return
  }
  await store.saveSchedule()
  await announce(store.scheduleError ?? 'Schedule saved.')
}

async function onSaveChannel(name: ChannelName): Promise<void> {
  await store.saveChannel(name)
  await announce(store.channelErrors[name] ?? `${CHANNEL_LABELS[name]} saved.`)
}

async function onSendTest(name: ChannelName): Promise<void> {
  await store.sendTest(name)
  const result = store.testResults[name]
  await announce(
    result ? `${CHANNEL_LABELS[name]} test: ${result.statusLabel}.` : (store.channelErrors[name] ?? ''),
  )
}

async function onConfirm(name: ChannelName): Promise<void> {
  await store.confirmTest(name)
  await announce(store.channelErrors[name] ?? `${CHANNEL_LABELS[name]} test confirmed.`)
}

async function onEnable(name: ChannelName): Promise<void> {
  await store.setChannelEnabled(name, true)
  await announce(store.channelErrors[name] ?? `${CHANNEL_LABELS[name]} turned on.`)
}

async function onDeleteSecret(name: ChannelName, secret: string): Promise<void> {
  await store.deleteSecret(name, secret as Parameters<typeof store.deleteSecret>[1])
  await announce(store.channelErrors[name] ?? 'Saved secret deleted.')
}

async function onDryRun(): Promise<void> {
  await store.runDryRun()
  await announce(store.dryRunError ?? dryRunText.value)
}

async function onGenerate(): Promise<void> {
  await store.generateSetupScript()
  await announce(store.setupError ?? 'Setup script ready.')
}

async function onCopy(): Promise<void> {
  const script = store.setupScript?.script
  if (script === undefined) {
    return
  }
  try {
    await navigator.clipboard.writeText(script)
    await announce('Setup script copied.')
  } catch {
    await announce('Copy failed. Select the script text instead.')
  }
}

function onDownload(): void {
  const setup = store.setupScript
  if (setup === null) {
    return
  }
  const url = URL.createObjectURL(new Blob([setup.script], { type: 'text/plain' }))
  const link = document.createElement('a')
  link.href = url
  link.download = setup.filename
  link.click()
  URL.revokeObjectURL(url)
  void announce(`Downloaded ${setup.filename}.`)
}

/** The stale warning's action: bring the setup section into view and put the caret on its button. */
function onStaleSetup(): void {
  setupSection.value?.scrollIntoView?.({ block: 'start' })
  generateButton.value?.focus()
}

onMounted(() => {
  void store.load()
})

onUnmounted(() => {
  store.clearSecretDrafts()
})
</script>

<template>
  <div class="sch" data-od-id="settings-schedule">
    <p v-if="store.vm === null && store.loadError === null" class="help">
      Loading the schedule…
    </p>
    <div v-if="store.loadError !== null" class="alert alert-danger" role="alert">
      <AppIcon name="alert" />
      <p>{{ store.loadError }}</p>
      <button
        type="button"
        class="btn btn-sm act"
        @click="store.vm !== null ? store.refresh() : store.load()"
      >
        Retry
      </button>
    </div>

    <template v-if="vm">
      <div v-if="readOnly" class="alert alert-info" data-od-id="schedule-remote-readonly">
        <AppIcon name="lock" />
        <p>
          <b>Delivery settings can only be changed on this PC.</b> Sources, topic and destinations
          are hidden here, and saved secrets are never shown.
        </p>
      </div>

      <section class="section" data-od-id="schedule-form">
        <div class="section-head">
          <span class="tile"><AppIcon name="clock" /></span>
          <h3>Daily digest</h3>
          <span class="sub">Runs on this PC, even when the app is closed</span>
        </div>
        <div class="set-body">
          <button
            type="button"
            class="theme-sw tall"
            role="switch"
            :aria-checked="enabledAria"
            :disabled="locked"
            data-od-id="schedule-enabled"
            @click="store.scheduleDraft.enabled = !store.scheduleDraft.enabled"
          >
            <span class="lbl">
              Enabled
              <span class="help">Collects one digest a day and sends it to every Active channel.</span>
            </span>
            <span class="track" aria-hidden="true" />
          </button>

          <div class="set-grid">
            <label class="set-field">
              Time
              <input
                class="input"
                type="time"
                :value="formTime"
                :disabled="locked"
                :aria-invalid="timeError ? 'true' : 'false'"
                :aria-describedby="timeError ? 'sch-time-err' : undefined"
                data-od-id="schedule-time"
                @input="store.scheduleDraft.time = ($event.target as HTMLInputElement).value"
              />
            </label>
            <label class="set-field">
              Timezone
              <select
                class="input"
                :value="formTimezone"
                :disabled="locked"
                data-od-id="schedule-timezone"
                @change="store.scheduleDraft.timezone = ($event.target as HTMLSelectElement).value"
              >
                <option v-for="zone in zoneOptions" :key="zone" :value="zone">{{ zone }}</option>
              </select>
            </label>
            <label v-if="!readOnly" class="set-field">
              Topic (optional)
              <input
                class="input"
                :value="store.scheduleDraft.topic"
                placeholder="e.g. open-weight models"
                autocomplete="off"
                spellcheck="false"
                :disabled="locked"
                data-od-id="schedule-topic"
                @input="store.scheduleDraft.topic = ($event.target as HTMLInputElement).value"
              />
            </label>
          </div>
          <p v-if="timeError" id="sch-time-err" class="err-msg" role="alert">
            <AppIcon name="alert" />{{ timeError }}
          </p>

          <div v-if="lateTime" class="alert alert-warn" data-od-id="schedule-late-time">
            <AppIcon name="alert" />
            <p>
              Checks run every 15 minutes and none runs between 23:45 and midnight, so this digest
              can be missed. Choose 23:45 or earlier.
            </p>
          </div>

          <template v-if="!readOnly">
            <fieldset
              class="sch-srcs"
              :aria-invalid="sourceError ? 'true' : 'false'"
              :aria-describedby="sourceError ? 'sch-src-help sch-src-err' : 'sch-src-help'"
              data-od-id="schedule-sources"
            >
              <legend>Sources</legend>
              <label v-for="[key, label] in SOURCE_OPTIONS" :key="key" class="src-chk">
                <input
                  type="checkbox"
                  :value="key"
                  :checked="store.scheduleDraft.sources.includes(key)"
                  :disabled="locked"
                  @change="toggleSource(key, ($event.target as HTMLInputElement).checked)"
                />
                <span><i class="box"><AppIcon name="check" /></i><SourceLogo :kind="key" />{{ label }}</span>
              </label>
            </fieldset>
            <p v-if="sourceError" id="sch-src-err" class="err-msg" role="alert">
              <AppIcon name="alert" />{{ sourceError }}
            </p>
            <p id="sch-src-help" class="help">
              Item counts and output language follow your Sources settings.
            </p>
            <div v-if="showCap" class="alert alert-info" data-od-id="schedule-juya-cap">
              <AppIcon name="info" />
              <p>Scheduled runs summarize up to 20 Juya stories.</p>
            </div>
          </template>

          <p class="sch-next" data-od-id="schedule-next-due">
            <AppIcon name="clock" />
            <span>{{ nextDueText }}</span>
            <span v-if="owedText" class="help">{{ owedText }}</span>
          </p>
          <p class="help" data-od-id="schedule-takes-effect">
            Changes apply from the next future time. A time already passed today waits until tomorrow.
          </p>
        </div>
        <div class="key-actions">
          <button
            type="button"
            class="btn btn-primary"
            data-od-id="schedule-save"
            :disabled="locked || store.scheduleSaving || store.previewLoading"
            @click="onSaveSchedule"
          >
            Save schedule
          </button>
          <span
            v-if="store.scheduleSaved && !store.scheduleDirty && store.scheduleError === null"
            class="help"
            >Saved.</span
          >
          <p v-if="store.scheduleError !== null" class="err-msg" role="alert">
            <AppIcon name="alert" />{{ store.scheduleError }}
          </p>
        </div>
      </section>

      <div
        v-if="vm.lastCheck.stale"
        class="alert alert-warn stackable"
        role="alert"
        data-od-id="schedule-stale-warning"
      >
        <AppIcon name="alert" />
        <p>
          <b>No check in the last 45 minutes.</b> The Windows task may not be installed or may not
          be running.
        </p>
        <button
          v-if="!readOnly"
          type="button"
          class="btn btn-sm act"
          data-od-id="schedule-stale-setup"
          @click="onStaleSetup"
        >
          Set up Windows task
        </button>
      </div>

      <section class="section" data-od-id="schedule-status">
        <div class="sch-status">
          <div class="sch-fact" data-od-id="schedule-last-check">
            <span>Last check</span>
            <b>{{ lastCheckText }}</b>
          </div>
          <div class="sch-fact" data-od-id="schedule-last-outcome">
            <span>Last outcome</span>
            <b>{{ lastRunText }}</b>
            <span v-if="vm.lastRun?.reason">{{ vm.lastRun.reason }}</span>
            <span v-if="vm.lastDelivery">
              Last delivery: {{ vm.lastDelivery.channelLabel }} · {{ vm.lastDelivery.statusLabel }}
            </span>
          </div>
        </div>
      </section>

      <div class="sch-group">
        <h3>Channels</h3>
        <p class="help">
          One destination per channel. Digests go only to Active channels. “Accepted by provider”
          means the provider took the message, not that it reached the inbox.
        </p>
      </div>

      <ChannelCard
        v-for="item in channels"
        :key="item.channel"
        :channel="item"
        :draft="draftOf(item.channel)"
        :dirty="store.channelDirty[item.channel]"
        :destination-warning="store.destinationWarnings[item.channel]"
        :error="store.channelErrors[item.channel] ?? null"
        :saved="store.channelSaved[item.channel] === true && !store.channelDirty[item.channel]"
        :timezone="vm.timezone"
        :test-result="store.testResults[item.channel] ?? null"
        :busy="store.busy[item.channel] ?? null"
        :read-only="readOnly"
        :secret-key-configured="vm.secretKeyConfigured"
        :pending-test-at="pendingTestAt(item.channel)"
        :loading="store.loading"
        :stale-test="store.stalePendingTests[item.channel] === true"
        @update="(field, value) => setDraft(item.channel, field, value)"
        @save="onSaveChannel(item.channel)"
        @test="onSendTest(item.channel)"
        @confirm="onConfirm(item.channel)"
        @enable="onEnable(item.channel)"
        @delete-secret="(name) => onDeleteSecret(item.channel, name)"
      />

      <section ref="setup" class="section" tabindex="-1" data-od-id="schedule-setup">
        <div class="section-head">
          <span class="tile"><AppIcon name="terminal" /></span>
          <h3>Windows setup</h3>
          <span class="sub">Task Scheduler</span>
        </div>
        <div class="set-body">
          <p class="sch-p">
            A Windows Task Scheduler entry runs a check every 15 minutes while you’re signed in, also
            when the PC is locked. It never wakes the PC. The app never installs the task itself: you
            run the script once.
          </p>
          <div class="sch-row">
            <button
              ref="generate"
              type="button"
              class="btn"
              :disabled="readOnly"
              data-od-id="generate-setup-script"
              @click="onGenerate"
            >
              <AppIcon name="terminal" />Generate setup script
            </button>
            <button
              type="button"
              class="btn btn-ghost"
              :disabled="readOnly"
              data-od-id="schedule-dry-run"
              @click="onDryRun"
            >
              <AppIcon name="refresh" />Check now (dry run)
            </button>
          </div>
          <p v-if="dryRunText" class="help" data-od-id="schedule-dry-run-result">{{ dryRunText }}</p>
          <p v-if="store.setupError !== null" class="err-msg" role="alert">
            <AppIcon name="alert" />{{ store.setupError }}
          </p>
          <div v-if="store.setupScript" class="sch-script" data-od-id="setup-script-preview">
            <div class="sch-script-head">
              <span class="mono muted">{{ store.setupScript.filename }}</span>
              <span class="grow" />
              <button
                type="button"
                class="btn btn-sm"
                :disabled="readOnly"
                data-od-id="setup-script-copy"
                @click="onCopy"
              >
                <AppIcon name="copy" />Copy
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :disabled="readOnly"
                data-od-id="setup-script-download"
                @click="onDownload"
              >
                <AppIcon name="download" />Download
              </button>
            </div>
            <pre class="sch-code" tabindex="0" aria-label="Setup script, read-only"><code>{{ store.setupScript.script }}</code></pre>
            <p class="help">
              Running it again compares with the existing task and asks before changing it. It contains
              no passwords.
            </p>
          </div>
        </div>
      </section>

      <section class="section">
        <div class="section-head">
          <h3>Delivery history</h3>
          <span class="sub">Deliveries and tests, newest first</span>
        </div>
        <p class="help dh-zone">Times are in {{ vm.timezone }}.</p>
        <div class="dh-wrap" data-od-id="delivery-history">
          <table class="dh-table">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Channel</th>
                <th scope="col">Result</th>
                <th scope="col">Attempts</th>
                <th scope="col">Detail</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="record in vm.records"
                :key="record.id"
                :data-od-id="record.kind === 'test' ? 'delivery-test' : `delivery-${record.status}`"
              >
                <td data-label="Date" class="mono">
                  {{ formatRecordWhen(record, vm.timezone) }}
                </td>
                <td data-label="Channel">{{ record.channelLabel }}</td>
                <td data-label="Result">
                  <span class="res-cell">
                    <span v-if="record.kind === 'test'" class="chip">Test</span>
                    <span class="res" :class="`res-${RESULT_TONE[record.status]}`">
                      <AppIcon :name="RESULT_ICON[record.status]" />{{ record.statusLabel }}
                    </span>
                  </span>
                </td>
                <td data-label="Attempts" class="num">
                  {{ record.kind === 'test' ? record.attempts : `${record.attempts} of 3` }}
                </td>
                <td data-label="Detail">
                  {{ record.error ?? '' }}
                  <span
                    v-if="record.status === 'retryable' && record.nextAttemptAt"
                    class="help"
                    data-od-id="delivery-next-attempt"
                    >Retry after
                    {{ formatRecordWhen({ date: null, createdAt: record.nextAttemptAt }, vm.timezone) }}</span
                  >
                </td>
              </tr>
            </tbody>
          </table>
          <p v-if="vm.records.length === 0" class="help dh-empty">No deliveries or tests yet.</p>
        </div>
        <div class="table-note">
          Accepted by provider means the provider took the message. It doesn’t confirm that it reached
          the inbox.
        </div>
      </section>
    </template>

    <p class="sr-only" role="status" aria-live="polite" data-od-id="schedule-announcer">
      {{ announcement }}
    </p>
  </div>
</template>
