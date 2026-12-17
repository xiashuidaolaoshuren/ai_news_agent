<script setup lang="ts">
import { reactive } from 'vue'
import AppIcon from '@/components/ui/AppIcon.vue'
import AvatarTile from '@/components/thread/AvatarTile.vue'
import { riseStyle } from '@/lib/motion'
import { t, type LabelKey } from '@/i18n/labels'
import type { EntryVm, RefVm } from '@/vm'

const props = defineProps<{
  entries: EntryVm[]
  digestId: number
  /** Set when the table arrived live, so each row reveals in turn. */
  animate?: boolean
  /** Where this table's rows start in the digest-wide stagger count. */
  startIndex?: number
  /** Research beside the row actions; only a conversation digest opts in. */
  research?: boolean
}>()

const emit = defineEmits<{
  deepdive: [ref: RefVm]
  ask: [ref: RefVm]
  research: [ref: RefVm]
  'goto-related': [ref: RefVm]
}>()

/** Table chrome follows the language of its rows; a table is one section. */
function tr(key: LabelKey, vars?: Record<string, string | number>): string {
  return t(props.entries[0]?.lang ?? 'en', key, vars)
}

function rowStyle(index: number): string | undefined {
  return props.animate === true ? riseStyle((props.startIndex ?? 0) + index) : undefined
}

function rowRef(entry: EntryVm): RefVm {
  return {
    digestId: props.digestId,
    rank: entry.rank,
    title: entry.hf?.modelId ?? entry.title,
    lang: entry.lang,
  }
}

function relatedRef(rank: number): RefVm {
  return {
    digestId: props.digestId,
    rank,
    title: `#${rank}`,
  }
}

const VISIBLE_VARIANTS = 2
const expandedVariants = reactive<Record<string, boolean>>({})

function variantsOf(entry: EntryVm) {
  return entry.hf?.variants ?? []
}

function visibleVariants(entry: EntryVm) {
  const variants = variantsOf(entry)
  return expandedVariants[entry.key] ? variants : variants.slice(0, VISIBLE_VARIANTS)
}

function extraVariantCount(entry: EntryVm): number {
  return Math.max(0, variantsOf(entry).length - VISIBLE_VARIANTS)
}

function toggleVariants(entry: EntryVm): void {
  expandedVariants[entry.key] = !expandedVariants[entry.key]
}

function variantsId(entry: EntryVm): string {
  return `hf-variants-${props.digestId}-${entry.rank}`
}
</script>

<template>
  <div class="table-wrap">
    <table data-od-id="hf-comparison-table">
      <thead>
        <tr>
          <th scope="col">{{ tr('hfRank') }}</th>
          <th scope="col">{{ tr('hfModel') }}</th>
          <th scope="col">{{ tr('hfLink') }}</th>
          <th scope="col" class="r">{{ tr('hfTrending') }}</th>
          <th scope="col" class="r">{{ tr('hfDownloads') }}</th>
          <th scope="col" class="r">{{ tr('hfLikes') }}</th>
          <th scope="col">{{ tr('hfPipeline') }}</th>
          <th scope="col">{{ tr('hfVariants') }}</th>
          <th scope="col" class="acts">{{ tr('hfActions') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="(entry, index) in props.entries"
          :key="entry.key"
          class="hf-row"
          :class="{ rise: props.animate === true }"
          :style="rowStyle(index)"
          :data-ref="`d${props.digestId}-${entry.rank}`"
          :data-od-id="`hf-row-${entry.rank}`"
        >
          <td class="mono muted hf-rank" :data-label="tr('hfRank')">#{{ entry.rank }}</td>
          <td class="model" :data-label="tr('hfModel')">
            <span class="model-cell">
              <AvatarTile :avatar="entry.avatar" />
              <b>{{ entry.hf?.modelId ?? entry.title }}</b>
            </span>
            <div
              v-if="entry.relatedRanks && entry.relatedRanks.length > 0"
              class="row-related"
            >
              <button
                v-for="relatedRank in entry.relatedRanks"
                :key="`hf-related-${relatedRank}`"
                type="button"
                class="chip rel-chip"
                :data-od-id="`related-${relatedRank}`"
                :aria-label="tr('relatedAria', { n: relatedRank })"
                @click="emit('goto-related', relatedRef(relatedRank))"
              >
                {{ tr('relatedChip', { n: relatedRank }) }}
              </button>
            </div>
          </td>
          <td class="hf-link" :data-label="tr('hfLink')">
            <a
              v-if="entry.url"
              class="ext"
              :href="entry.url"
              target="_blank"
              rel="noopener"
              :aria-label="tr('hfOpen', { id: entry.hf?.modelId ?? entry.title })"
              >hf.co<AppIcon name="ext" /></a
            >
          </td>
          <td class="r num hf-trending" :data-label="tr('hfTrending')">{{ entry.hf?.trending ?? '—' }}</td>
          <td class="r num hf-downloads" :data-label="tr('hfDownloads')">{{ entry.hf?.downloads30d ?? '—' }}</td>
          <td class="r num hf-likes" :data-label="tr('hfLikes')">{{ entry.hf?.likes ?? '—' }}</td>
          <td class="hf-pipeline" :data-label="tr('hfPipeline')">
            <span v-if="entry.hf?.pipeline" class="pill">{{ entry.hf.pipeline }}</span>
            <span v-else>—</span>
          </td>
          <td class="var" :data-label="tr('hfVariants')">
            <div :id="variantsId(entry)" class="variant-list">
              <template v-if="entry.hf?.baseModel || variantsOf(entry).length">
                <span v-if="entry.hf?.baseModel" class="pill">{{ entry.hf.baseModel }}</span>
                <span v-for="variant in visibleVariants(entry)" :key="variant.sourceId" class="var-item">
                  {{ variant.title }}<br /><code>{{ variant.sourceId }}</code>
                </span>
              </template>
              <span v-else :aria-label="tr('hfNone')">—</span>
            </div>
            <button
              v-if="extraVariantCount(entry) > 0"
              type="button"
              class="link-btn var-toggle"
              :aria-expanded="expandedVariants[entry.key] === true"
              :aria-controls="variantsId(entry)"
              @click="toggleVariants(entry)"
            >
              {{
                expandedVariants[entry.key]
                  ? tr('showFewerVariants')
                  : tr('showMoreVariants', { n: extraVariantCount(entry) })
              }}
            </button>
          </td>
          <td class="acts" :data-label="tr('hfActions')">
            <div class="row-acts">
              <button
                type="button"
                class="link-btn"
                :data-od-id="`deepdive-hf-${entry.rank}`"
                :aria-label="tr('hfDeepAria', { title: rowRef(entry).title })"
                @click="emit('deepdive', rowRef(entry))"
              >
                <AppIcon name="layers" />{{ tr('deepDive') }}
              </button>
              <button
                type="button"
                class="link-btn"
                :data-od-id="`followup-hf-${entry.rank}`"
                :aria-label="tr('hfAskAria', { title: rowRef(entry).title })"
                @click="emit('ask', rowRef(entry))"
              >
                <AppIcon name="reply" />{{ tr('askAbout') }}
              </button>
              <button
                v-if="props.research"
                type="button"
                class="link-btn"
                :data-od-id="`research-hf-${entry.rank}`"
                :aria-label="tr('hfResearchAria', { title: rowRef(entry).title })"
                @click="emit('research', rowRef(entry))"
              >
                <AppIcon name="book" />{{ tr('research') }}
              </button>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <div class="table-note">
    {{ tr('hfNote') }}
  </div>
</template>

