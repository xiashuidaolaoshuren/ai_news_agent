<script setup lang="ts">
import { computed, ref } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import AvatarTile from '@/components/thread/AvatarTile.vue'
import EntryParagraphs from '@/components/thread/EntryParagraphs.vue'
import SourceTag from '@/components/thread/SourceTag.vue'
import { riseStyle } from '@/lib/motion'
import { t, type LabelKey } from '@/i18n/labels'
import { hostOf, sourceLabel } from '@/vm'
import type { EntryVm, RefVm } from '@/vm'

const props = withDefaults(
  defineProps<{
    entry: EntryVm
    /** Digest id for follow-up targets (not the display ref string). */
    digestId: number
    /** Stagger position when this row arrived live; null keeps it still. */
    rise?: number | null
    /** Deep dive and Ask buttons; off for a digest the conversation cannot target. */
    actions?: boolean
    /** Research beside the other actions; only a conversation digest opts in. */
    research?: boolean
  }>(),
  { actions: true, research: false },
)

const emit = defineEmits<{
  deepdive: [ref: RefVm]
  ask: [ref: RefVm]
  research: [ref: RefVm]
  'goto-related': [ref: RefVm]
}>()

function refForEntry(): RefVm {
  return {
    digestId: props.digestId,
    rank: props.entry.rank,
    title: props.entry.title,
    lang: props.entry.lang,
  }
}

/** Chrome label in the entry's own language. */
function tr(key: LabelKey, vars?: Record<string, string | number>): string {
  return t(props.entry.lang, key, vars)
}

function relatedRef(rank: number): RefVm {
  return {
    digestId: props.digestId,
    rank,
    title: `#${rank}`,
  }
}

/** Juya stories link to the original story, everything else to the entry url. */
const externalUrl = computed(() => props.entry.juya?.originalUrl ?? props.entry.url)
const externalHost = computed(() => hostOf(externalUrl.value))
/**
 * The line after the source tag. Without metadata it falls back to the
 * publisher name, unless that only repeats the tag.
 */
const sourceText = computed<string | null>(() => {
  if (props.entry.juya?.topic) {
    return props.entry.juya.topic
  }
  if (props.entry.kind === 'openrouter') {
    return t(props.entry.lang, 'newModel')
  }
  if (props.entry.meta) {
    return props.entry.meta
  }
  const name = props.entry.sourceName
  return name.toLowerCase() === sourceLabel(props.entry.kind).toLowerCase() ? null : name
})

/** True while this row holds a stagger position, which is what `.rise` needs. */
const rises = computed(() => props.rise !== null && props.rise !== undefined)

/** Juya stories get their own labels and a compact, expandable body. */
const isJuya = computed(() => props.entry.juya !== undefined)
const expanded = ref(false)
const background = computed(() => props.entry.juya?.background ?? null)

/** Character budgets for the collapsed view, close to three and two lines. */
const COLLAPSED_SUMMARY_MAX = 120
const COLLAPSED_WHY_MAX = 90

const labels = computed(() => ({
  summary: t(props.entry.lang, 'summary'),
  why: t(props.entry.lang, 'whyItMatters'),
  background: t(props.entry.lang, 'background'),
}))

/**
 * Show the disclosure whenever expanding reveals something: background text,
 * a second paragraph, or prose past the collapsed character budget.
 */
const showsDisclosure = computed(() => {
  if (!isJuya.value) {
    return false
  }
  if (background.value !== null) {
    return true
  }
  const summary = props.entry.summary ?? ''
  const why = props.entry.whyItMatters ?? ''
  return (
    summary.length > COLLAPSED_SUMMARY_MAX ||
    why.length > COLLAPSED_WHY_MAX ||
    summary.includes('\n\n') ||
    why.includes('\n\n')
  )
})

const showsBackground = computed(
  () => isJuya.value && expanded.value && background.value !== null,
)
</script>

<template>
  <li
    class="entry"
    :class="{ rise: rises }"
    :style="riseStyle(props.rise)"
    :data-ref="`d${props.digestId}-${props.entry.rank}`"
    :data-od-id="`entry-${props.entry.kind}-${props.entry.rank}`"
  >
    <div class="rank">#{{ props.entry.rank }}</div>
    <div>
      <h4>
        <AvatarTile :avatar="props.entry.avatar" />
        <a
          v-if="props.entry.url"
          :href="props.entry.url"
          target="_blank"
          rel="noopener"
          :data-preview="props.entry.previewUrl ?? undefined"
          >{{ props.entry.title }}</a
        >
        <span v-else>{{ props.entry.title }}</span>
      </h4>

      <div class="entry-src">
        <SourceTag :kind="props.entry.kind" />
        <span v-if="sourceText">{{ sourceText }}</span>
        <a
          v-if="externalHost && externalUrl"
          class="ext"
          :href="externalUrl"
          target="_blank"
          rel="noopener"
          >{{ externalHost }}<AppIcon name="ext" /></a
        >
        <span
          v-if="props.entry.badge"
          class="badge-fake badge-ok"
          :data-od-id="`badge-free-${props.entry.rank}`"
          >{{ props.entry.badge }}</span
        >
        <button
          v-for="relatedRank in props.entry.relatedRanks ?? []"
          :key="`related-${relatedRank}`"
          type="button"
          class="chip rel-chip"
          :data-od-id="`related-${relatedRank}`"
          :aria-label="tr('relatedAria', { n: relatedRank })"
          @click="emit('goto-related', relatedRef(relatedRank))"
        >
          {{ tr('relatedChip', { n: relatedRank }) }}
        </button>
      </div>

      <dl
        v-if="props.entry.spec"
        class="entry-body spec"
        :data-od-id="`openrouter-spec-${props.entry.rank}`"
      >
        <div v-for="field in props.entry.spec" :key="field.label">
          <dt>{{ field.label }}</dt>
          <dd class="num">{{ field.value }}</dd>
        </div>
      </dl>

      <dl
        v-if="props.entry.summary || props.entry.whyItMatters || showsBackground"
        class="entry-body"
        :class="{ 'entry-body-juya': isJuya }"
      >
        <div v-if="props.entry.summary">
          <dt>{{ labels.summary }}</dt>
          <dd :class="{ 'clamp-summary': isJuya && !expanded }">
            <EntryParagraphs v-if="isJuya" :text="props.entry.summary" />
            <template v-else>{{ props.entry.summary }}</template>
          </dd>
        </div>
        <div v-if="props.entry.whyItMatters">
          <dt>{{ labels.why }}</dt>
          <dd :class="{ 'clamp-why': isJuya && !expanded }">
            <EntryParagraphs v-if="isJuya" :text="props.entry.whyItMatters" />
            <template v-else>{{ props.entry.whyItMatters }}</template>
          </dd>
        </div>
        <div v-if="showsBackground">
          <dt>{{ labels.background }}</dt>
          <dd><EntryParagraphs :text="background" /></dd>
        </div>
      </dl>

      <p v-if="props.entry.caveat" class="entry-caveat">{{ props.entry.caveat }}</p>

      <div v-if="showsDisclosure" class="entry-details">
        <button
          type="button"
          class="link-btn entry-toggle"
          :aria-expanded="expanded"
          @click="expanded = !expanded"
        >
          {{ expanded ? tr('collapse') : tr('expand') }}
        </button>
      </div>

      <div v-if="props.actions" class="entry-foot">
        <button
          type="button"
          class="link-btn"
          :data-od-id="`deepdive-${props.entry.kind}-${props.entry.rank}`"
          @click="emit('deepdive', refForEntry())"
        >
          <AppIcon name="layers" />{{ tr('deepDive') }}
        </button>
        <button
          type="button"
          class="link-btn"
          :data-od-id="`followup-${props.entry.kind}-${props.entry.rank}`"
          @click="emit('ask', refForEntry())"
        >
          <AppIcon name="reply" />{{ tr('askAbout') }}
        </button>
        <button
          v-if="props.research"
          type="button"
          class="link-btn"
          :data-od-id="`research-${props.entry.kind}-${props.entry.rank}`"
          @click="emit('research', refForEntry())"
        >
          <AppIcon name="search" />{{ tr('research') }}
        </button>
      </div>
    </div>
  </li>
</template>
