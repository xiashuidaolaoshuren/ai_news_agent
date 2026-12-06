<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import ReconnectBanner from '@/components/thread/ReconnectBanner.vue'
import { t } from '@/i18n/labels'
import { prefersReducedMotion } from '@/lib/motion'
import { elapsedLabel, type RunVm } from '@/vm/run'

const props = defineProps<{
  run: RunVm
  /** Clock for the timer, injected by tests; production reads the wall clock. */
  now?: () => number
}>()

/** Reduced motion keeps the card still: a static icon, no sheen, and no spinner. */
const reduced = ref(prefersReducedMotion())

/** The wall clock the timer reads; updated once a second while the card is up. */
const nowMs = ref(Date.now())
let timer: number | null = null

onMounted(() => {
  nowMs.value = Date.now()
  timer = window.setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
})

onUnmounted(() => {
  if (timer !== null) {
    window.clearInterval(timer)
    timer = null
  }
})

const research = computed(() => props.run.research)
const retrieves = computed(() => research.value?.retrieves !== false)
const lang = computed(() => research.value?.lang ?? 'en')

const title = computed(() =>
  t(lang.value, retrieves.value ? 'researchRunning' : 'researchRunningSaved'),
)
const line = computed(() =>
  t(lang.value, retrieves.value ? 'researchRunLine' : 'researchRunSavedLine'),
)

const icon = computed(() => {
  if (!reduced.value) {
    return 'load'
  }
  return retrieves.value ? 'book' : 'archive'
})

const refLabel = computed(() => {
  const target = research.value?.ref
  return target === null || target === undefined
    ? ''
    : `d${target.digestId} #${target.rank}`
})

/** The entry's own title, unless the digest rows were not loaded and it is only a rank. */
const targetTitle = computed(() => {
  const target = research.value?.ref
  if (target === null || target === undefined) {
    return ''
  }
  return target.title === `#${target.rank}` ? '' : target.title
})

const elapsed = computed(() => {
  const startedAtMs = research.value?.startedAtMs
  if (startedAtMs === null || startedAtMs === undefined) {
    return null
  }
  const now = props.now ?? (() => nowMs.value)
  return elapsedLabel(startedAtMs, now())
})
</script>

<template>
  <div class="run" data-od-id="research-running">
    <div class="run-head">
      <AppIcon :name="icon" :class="{ spin: !reduced }" />
      <span class="run-title" aria-live="polite">
        {{ title }}
        <span v-if="refLabel" class="ref">{{ refLabel }}</span>
        <template v-if="targetTitle"> {{ targetTitle }}</template>
      </span>
      <span
        v-if="elapsed !== null"
        class="muted mono elapsed"
        role="timer"
        aria-live="off"
      >{{ elapsed }}</span>
    </div>

    <ReconnectBanner
      v-if="props.run.reconnect"
      :reconnect="props.run.reconnect"
      :leaving="props.run.reconnectLeaving"
    />

    <p class="help">{{ line }}</p>
  </div>
</template>
