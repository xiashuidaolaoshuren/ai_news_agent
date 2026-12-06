<script setup lang="ts">
import AppIcon from '@/components/ui/AppIcon.vue'
import { t, type UiLang } from '@/i18n/labels'
import type { ResearchUnavailableVm } from '@/vm/session'

/** Why research did not start, and the one action that can change that. */
const props = defineProps<{
  reason: ResearchUnavailableVm
  /** The reply's own text; shown as is when no action applies. */
  text: string
  lang: UiLang
}>()

const emit = defineEmits<{
  retry: []
  openKeys: []
}>()
</script>

<template>
  <div
    v-if="props.reason === 'tokenizer'"
    class="alert alert-warn stackable"
    role="alert"
    data-od-id="research-unavailable-tokenizer"
  >
    <AppIcon name="alert" />
    <p>
      <b>{{ t(props.lang, 'unavailableTokenizerLead') }}</b>{{ t(props.lang, 'unavailableTokenizerRest') }}
    </p>
    <button type="button" class="btn btn-sm act" @click="emit('retry')">
      <AppIcon name="refresh" />{{ t(props.lang, 'tryAgain') }}
    </button>
  </div>
  <div
    v-else-if="props.reason === 'no_model'"
    class="alert alert-warn stackable"
    role="alert"
    data-od-id="research-unavailable-model"
  >
    <AppIcon name="alert" />
    <p>
      <b>{{ t(props.lang, 'unavailableModelLead') }}</b>{{ t(props.lang, 'unavailableModelRest') }}
    </p>
    <button type="button" class="btn btn-sm act" @click="emit('openKeys')">
      <AppIcon name="gear" />{{ t(props.lang, 'openSettingsButton') }}
    </button>
  </div>
  <div
    v-else
    class="alert alert-warn stackable"
    role="alert"
    data-od-id="research-unavailable-handoff"
  >
    <AppIcon name="alert" />
    <p>{{ props.text }}</p>
  </div>
</template>
