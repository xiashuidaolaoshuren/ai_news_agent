<script setup lang="ts">
import { computed } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import { t } from '@/i18n/labels'
import type { ResearchOfferVm } from '@/vm/session'

/**
 * An Ask reply's offer to research the same question for its entry. Only the
 * newest reply's offer is live; the API reports that, and a later message on
 * screen retires it at once.
 */
const props = defineProps<{
  offer: ResearchOfferVm
  /** True when a message follows this reply, so the offer is no longer live. */
  answered: boolean
}>()

const emit = defineEmits<{ start: [] }>()

const enabled = computed(() => props.offer.active && !props.answered)
</script>

<template>
  <div
    class="ra-offer"
    :lang="props.offer.lang === 'zh-CN' ? 'zh-Hans' : 'en'"
    data-od-id="research-offer"
  >
    <p>{{ t(props.offer.lang, 'offerLead') }}</p>
    <button
      type="button"
      class="btn btn-sm"
      :disabled="!enabled"
      data-od-id="research-offer-start"
      @click="emit('start')"
    >
      <AppIcon name="book" />{{ t(props.offer.lang, 'offerButton') }}
    </button>
  </div>
</template>
