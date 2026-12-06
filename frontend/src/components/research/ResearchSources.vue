<script setup lang="ts">
import AppIcon from '@/components/ui/AppIcon.vue'
import { t, type UiLang } from '@/i18n/labels'
import {
  readTimeKindOf,
  readTimeLabel,
  sourceRelationshipLabel,
  sourceStatusLabel,
  type ResearchSourceVm,
  type ResearchStatus,
} from '@/vm/research'

const props = defineProps<{
  sources: ResearchSourceVm[]
  lang: UiLang
  /** Clock for the read times, injected by tests; production reads the wall clock. */
  now?: () => Date
}>()

const STATUS_ICONS: Record<ResearchStatus, 'check' | 'info' | 'ban'> = {
  read: 'check',
  part: 'info',
  unsupported: 'ban',
  inaccessible: 'ban',
  refused: 'ban',
  failed: 'ban',
}

/** A reused complete row says it was read in its read time, so it shows no status. */
function showStatus(source: ResearchSourceVm): boolean {
  return !(source.reused && source.status === 'read')
}

function readLabel(source: ResearchSourceVm): string {
  if (source.readAt === null) {
    return ''
  }
  const now = props.now?.() ?? new Date()
  return readTimeLabel(source.readAt, now, props.lang, readTimeKindOf(source))
}
</script>

<template>
  <ol class="src-list">
    <li v-for="source in props.sources" :key="source.number">
      <span class="mono n">[{{ source.number }}]</span>
      <div>
        <div class="s-t">
          <!-- Only a source that was read links out; an unread one was never opened. -->
          <a
            v-if="source.linkable"
            class="hp"
            :href="source.url"
            :title="source.url"
            target="_blank"
            rel="noopener"
            :data-od-id="`research-source-${source.number}`"
          >
            <span class="hp-a">{{ source.hostPath.head }}</span
            ><span class="hp-b">{{ source.hostPath.tail }}</span>
            <AppIcon name="ext" />
          </a>
          <span v-else class="hp" :title="source.url">
            <span class="hp-a">{{ source.hostPath.head }}</span
            ><span class="hp-b">{{ source.hostPath.tail }}</span>
          </span>
        </div>
        <div class="s-meta">
          <span v-if="showStatus(source)" class="s-st">
            <AppIcon :name="STATUS_ICONS[source.status]" />{{
              sourceStatusLabel(source.status, props.lang)
            }}
          </span>
          <span v-if="source.relationship">{{
            sourceRelationshipLabel(source.relationship, props.lang)
          }}</span>
          <span v-if="readLabel(source)">{{ readLabel(source) }}</span>
        </div>
        <p v-if="!source.read" class="help">{{ t(props.lang, 'researchNotRead') }}</p>
      </div>
    </li>
  </ol>
</template>
