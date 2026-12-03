<script setup lang="ts">
import { computed, onMounted, onUnmounted, useTemplateRef } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import RefChip from '@/components/thread/RefChip.vue'
import SourceLogo from '@/components/thread/SourceLogo.vue'
import { t } from '@/i18n/labels'
import type { ComposerVm } from '@/vm/composer'

const props = defineProps<{ vm: ComposerVm }>()

const emit = defineEmits<{
  send: []
  cancel: []
  updateText: [text: string]
  toggleSource: [name: string]
  removeRef: []
  openSettings: [name: string | null]
  dismissCounts: []
}>()

const dock = useTemplateRef<HTMLElement>('dock')
const input = useTemplateRef<HTMLTextAreaElement>('input')

const hasErrors = computed(() => Object.keys(props.vm.errors).length > 0)

/** Research and saved scopes read no connector, so their sources are off. */
const scoped = computed(() => props.vm.scope === 'research' || props.vm.scope === 'record')

/** The chrome follows the staged entry's language; a plain Ask stays English. */
const scopeLang = computed(() => props.vm.ref?.lang ?? 'en')

const scopeHelp = computed<string | null>(() => {
  if (props.vm.scope === 'research') {
    return t(scopeLang.value, 'scopeHelpResearch')
  }
  if (props.vm.scope === 'record') {
    return t(scopeLang.value, 'scopeHelpSaved')
  }
  return null
})

const sendLabel = computed(() => {
  if (props.vm.scope === 'research') {
    return t(scopeLang.value, 'startResearch')
  }
  if (props.vm.scope === 'record') {
    return t(scopeLang.value, 'askButton')
  }
  return 'Send'
})

const sourcesOffReason = computed(() =>
  props.vm.scope === 'research'
    ? 'Sources aren’t used for research'
    : 'Sources aren’t used for saved evidence',
)

const enterVerb = computed(() => {
  if (props.vm.scope === 'research') {
    return 'start research'
  }
  return props.vm.scope === 'record' ? 'ask' : 'send'
})

/** Copy for the notice strip; a blocked send outranks the running notice. */
const NOTICE_COPY: Record<'running' | 'reconnecting', string> = {
  running: 'A request is running in this conversation. You can draft your next message.',
  reconnecting: 'Reconnecting to the running request…',
}

function errorList(): { id: string; message: string }[] {
  const { errors } = props.vm
  return [
    { id: 'err-text', message: errors.text },
    { id: 'err-sources', message: errors.sources },
    { id: 'err-send', message: errors.send },
    { id: 'err-prefs', message: errors.prefs },
  ].filter((item): item is { id: string; message: string } => item.message !== undefined)
}

/** Enter sends; Shift+Enter is a newline; a keypress during composition is the IME's. */
function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) {
    return
  }
  event.preventDefault()
  emit('send')
}

function onInput(event: Event): void {
  emit('updateText', (event.target as HTMLTextAreaElement).value)
}

/**
 * The dock floats over the thread, so the prototype publishes its height as
 * `--dock-h` for the thread's bottom padding, and shifts left by the thread's
 * scrollbar. The observer watches both, as the prototype's does.
 */
let observer: ResizeObserver | null = null

function syncDock(): void {
  const element = dock.value
  const chat = element?.parentElement ?? null
  if (element === null || chat === null) {
    return
  }
  chat.style.setProperty('--dock-h', `${element.offsetHeight}px`)
  const thread = chat.querySelector<HTMLElement>('.thread')
  if (thread !== null) {
    element.style.right = `${thread.offsetWidth - thread.clientWidth}px`
  }
}

onMounted(() => {
  syncDock()
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(syncDock)
    if (dock.value !== null) {
      observer.observe(dock.value)
    }
    const thread = dock.value?.parentElement?.querySelector('.thread')
    if (thread !== undefined && thread !== null) {
      observer.observe(thread)
    }
  }
})

onUnmounted(() => {
  observer?.disconnect()
  observer = null
})

defineExpose({
  focus(): void {
    input.value?.focus()
  },
})
</script>

<template>
  <div ref="dock" class="composer-dock">
    <div
      v-if="!props.vm.countsSeen"
      class="alert alert-info dock-note"
      role="status"
      data-od-id="source-count-notice"
    >
      <AppIcon name="info" />
      <p>New requests use the global source counts from Settings, initially 5 per source.</p>
      <button type="button" class="link-btn" @click="emit('openSettings', null)">
        Open Settings
      </button>
      <button type="button" class="icon-btn" aria-label="Dismiss notice" @click="emit('dismissCounts')">
        <AppIcon name="close" />
      </button>
    </div>
    <form
      class="composer"
      :class="{ invalid: hasErrors }"
      novalidate
      data-od-id="composer"
      @submit.prevent="emit('send')"
    >
      <div
        v-if="props.vm.notice === 'blocked'"
        class="c-notice warn"
        role="alert"
        data-od-id="busy-blocked-notice"
      >
        <AppIcon name="alert" />Not sent. This conversation already has a request running — wait for
        the reply or cancel it.
      </div>
      <div
        v-else-if="props.vm.notice !== 'none'"
        class="c-notice info"
        role="status"
        data-od-id="busy-notice"
      >
        <AppIcon name="load" class="spin" />{{ NOTICE_COPY[props.vm.notice] }}
      </div>
      <div
        v-else-if="props.vm.loadFailed"
        class="c-notice warn"
        role="status"
        data-od-id="load-failed-notice"
      >
        <AppIcon name="alert" />This conversation didn't load. Retry above before sending.
      </div>
      <div
        v-else-if="props.vm.confirmPending"
        class="c-notice warn"
        role="alert"
        data-od-id="confirm-pending-notice"
      >
        <AppIcon name="alert" />Not sent. Continue or cancel the Juya request above first.
      </div>
      <div
        v-else-if="props.vm.confirmCancelled !== null"
        class="c-notice info"
        role="status"
        data-od-id="confirm-cancelled-notice"
      >
        <AppIcon name="info" />{{ props.vm.confirmCancelled }}
      </div>

      <div v-if="props.vm.ref !== null" class="c-refs" :class="{ scoped }">
        <RefChip
          :ref-vm="props.vm.ref"
          od-id="composer-ref-chip"
          :scope="props.vm.scope === 'none' ? undefined : props.vm.scope"
          removable
          @remove="emit('removeRef')"
        />
        <p
          v-if="scopeHelp !== null"
          id="scope-help"
          class="help"
          data-od-id="scope-help"
        >
          {{ scopeHelp }}
        </p>
      </div>

      <label class="sr-only" for="msg">Message</label>
      <textarea
        id="msg"
        ref="input"
        rows="2"
        :placeholder="props.vm.placeholder"
        :value="props.vm.text"
        :aria-invalid="props.vm.errors.text !== undefined"
        :aria-describedby="props.vm.errors.text === undefined ? undefined : 'err-text'"
        data-od-id="composer-input"
        @input="onInput"
        @keydown="onKeydown"
      />

      <div class="c-bar">
        <fieldset
          class="sources"
          :aria-invalid="props.vm.errors.sources !== undefined"
          :aria-describedby="props.vm.errors.sources === undefined ? undefined : 'err-sources'"
          data-od-id="source-checkboxes"
        >
          <legend>Sources</legend>
          <span v-for="source in props.vm.sources" :key="source.name" class="src-item">
            <label class="src-chk">
              <input
                type="checkbox"
                :data-src="source.name"
                :checked="source.checked"
                :disabled="props.vm.busy || scoped"
                :aria-describedby="scoped ? 'src-off' : source.healthHint ? `src-tip-${source.name}` : undefined"
                @change="emit('toggleSource', source.name)"
              />
              <span>
                <i class="box"><AppIcon name="check" /></i>
                <SourceLogo v-if="source.kind !== null" :kind="source.kind" />{{ source.label }}
                <i v-if="source.healthHint" class="pip" aria-hidden="true" />
              </span>
            </label>
            <span
              v-if="source.healthHint"
              :id="`src-tip-${source.name}`"
              class="tip"
              role="tooltip"
            >
              {{ source.healthHint }}
            </span>
            <button
              type="button"
              class="src-gear"
              :aria-label="`${source.label} settings`"
              :title="source.name === 'github' ? undefined : `${source.label} settings`"
              :data-od-id="`source-settings-${source.name}`"
              @click="emit('openSettings', source.name)"
            >
              <AppIcon name="gear" />
            </button>
          </span>
        </fieldset>

        <div class="c-actions">
          <button
            v-if="props.vm.busy"
            type="button"
            class="btn btn-cancel"
            data-od-id="cancel-request"
            @click="emit('cancel')"
          >
            <AppIcon name="stop" />Cancel
          </button>
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="props.vm.busy || props.vm.loadFailed"
            :aria-disabled="props.vm.busy || props.vm.loadFailed ? 'true' : undefined"
            data-od-id="send-button"
          >
            <AppIcon :name="props.vm.scope === 'research' ? 'book' : 'up'" />{{ sendLabel }}
          </button>
        </div>
      </div>

      <div v-if="errorList().length > 0" class="c-errors" data-od-id="validation-errors">
        <p
          v-for="item in errorList()"
          :key="item.id"
          class="err-msg"
          :id="item.id"
        >
          <AppIcon name="alert" />{{ item.message }}
        </p>
      </div>
    </form>

    <div class="c-hint" :class="{ scoped }">
      <span>Enter to {{ enterVerb }} · Shift+Enter for a new line</span>
      <span v-if="scoped" id="src-off" data-od-id="sources-off-reason">{{ sourcesOffReason }}</span>
      <span v-else>One request at a time per conversation</span>
    </div>
  </div>
</template>
