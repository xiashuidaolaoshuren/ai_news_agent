<script setup lang="ts">
import { computed } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import { t } from '@/i18n/labels'
import type { RefVm } from '@/vm/types'

/** What the next message will do with this reference; absent on a plain reference. */
export type ChipScope = 'ask' | 'research' | 'record' | 'more'

const props = defineProps<{
  refVm: RefVm
  /** When true, the remove control is shown (composer). */
  removable?: boolean
  /** `composer-ref-chip` | `message-ref-chip` */
  odId: 'composer-ref-chip' | 'message-ref-chip'
  /** A staged scope names what the next send does; absent keeps the plain reference. */
  scope?: ChipScope
}>()

defineEmits<{ remove: [] }>()

const lang = computed(() => props.refVm.lang ?? 'en')

const SCOPE_ICON: Record<ChipScope, 'reply' | 'book' | 'archive'> = {
  ask: 'reply',
  research: 'book',
  record: 'archive',
  more: 'book',
}

const scopeName = computed(() => {
  if (props.scope === 'research') {
    return t(lang.value, 'scopeResearch')
  }
  if (props.scope === 'record') {
    return t(lang.value, 'scopeSaved')
  }
  if (props.scope === 'more') {
    return t(lang.value, 'scopeMore')
  }
  return t(lang.value, 'scopeAsk')
})

/** Research and saved chips tint apart from Ask, as the prototype does. */
const scopeClass = computed(() => {
  if (props.scope === 'research') {
    return 'scope-research'
  }
  if (props.scope === 'more') {
    return 'scope-more'
  }
  if (props.scope === 'record') {
    return 'scope-saved'
  }
  return ''
})

const removeLabel = computed(() =>
  t(lang.value, 'scopeRemove', {
    scope: scopeName.value,
    ref: `d${props.refVm.digestId} #${props.refVm.rank} ${props.refVm.title}`,
  }),
)
</script>

<template>
  <span
    v-if="props.scope !== undefined"
    class="chip ref-chip"
    :class="scopeClass"
    :title="props.refVm.title"
    :data-od-id="odId"
  >
    <AppIcon :name="SCOPE_ICON[props.scope]" />
    <span class="scope">{{ scopeName }} · </span>
    <b>{{ props.scope === 'record' ? 're: ' : '' }}d{{ refVm.digestId }} #{{ refVm.rank }}</b>
    <span class="t">{{ refVm.title }}</span>
    <button
      v-if="removable === true"
      type="button"
      class="icon-btn"
      :aria-label="removeLabel"
      @click="$emit('remove')"
    >
      <AppIcon name="close" />
    </button>
  </span>
  <span v-else class="chip ref-chip" :data-od-id="odId">
    <b>↳ d{{ refVm.digestId }} #{{ refVm.rank }}</b>
    <span class="t">{{ refVm.title }}</span>
    <button
      v-if="removable === true"
      type="button"
      class="icon-btn"
      :aria-label="`Remove reference to d${refVm.digestId} #${refVm.rank}`"
      @click="$emit('remove')"
    >
      <AppIcon name="close" />
    </button>
  </span>
</template>
