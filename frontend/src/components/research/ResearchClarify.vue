<script setup lang="ts">
import { computed } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import { t, type LabelKey } from '@/i18n/labels'
import type { ResearchClarificationVm } from '@/vm/session'

/**
 * A pending research question with one button per subject. The reply's stored text
 * is not shown: its semicolon list would repeat these choices.
 */
const props = defineProps<{
  clarification: ResearchClarificationVm
  messageId: number
  /** The next user message, when one follows the question; it answers it. */
  nextUserText?: string | null
}>()

const emit = defineEmits<{ choose: [text: string] }>()

const done = computed(() => props.nextUserText !== undefined && props.nextUserText !== null)

const matched = computed<string | null>(() => {
  const text = props.nextUserText?.trim().toLocaleLowerCase()
  if (text === undefined || text === '') {
    return null
  }
  return (
    props.clarification.choices.find(
      (choice) => choice.trim().toLocaleLowerCase() === text,
    ) ?? null
  )
})

/** The API decides whether the question is live; a later question replaces it. */
const enabled = computed(() => props.clarification.active && !done.value)

const lead = computed<LabelKey>(() =>
  props.clarification.kind === 'variant' ? 'clarifyVariant' : 'clarifyStory',
)
</script>

<template>
  <section
    class="section"
    role="group"
    :aria-labelledby="`cl-${props.messageId}`"
    :lang="props.clarification.lang === 'zh-CN' ? 'zh-Hans' : 'en'"
    data-od-id="research-clarify"
  >
    <div class="set-body">
      <p :id="`cl-${props.messageId}`" class="clarify-lead">
        {{ t(props.clarification.lang, lead) }}
      </p>
      <ul class="clarify" :lang="props.clarification.lang === 'zh-CN' ? 'zh-Hans' : 'en'">
        <li v-for="(choice, index) in props.clarification.choices" :key="choice">
          <button
            type="button"
            :disabled="!enabled"
            :aria-pressed="done ? choice === matched : undefined"
            :data-od-id="`clarify-choice-${index + 1}`"
            @click="emit('choose', choice)"
          >
            <span :class="{ 'mono-c': props.clarification.kind === 'variant' }">{{ choice }}</span>
            <AppIcon :name="done && choice === matched ? 'check' : 'chev'" />
          </button>
        </li>
      </ul>
      <p v-if="enabled" class="help">{{ t(props.clarification.lang, 'clarifyNoFetch') }}</p>
    </div>
  </section>
</template>
