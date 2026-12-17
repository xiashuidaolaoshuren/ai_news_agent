<script setup lang="ts">
import { computed, h, nextTick, ref } from 'vue'

import AppIcon from '@/components/ui/AppIcon.vue'
import ResearchSources from '@/components/research/ResearchSources.vue'
import { t } from '@/i18n/labels'
import {
  readTimeKindOf,
  readTimeLabel,
  sourceRelationshipLabel,
  textParagraphs,
  textSegments,
  type ResearchCitationVm,
  type ResearchFindingVm,
  type ResearchSourceVm,
  type ResearchViewVm,
} from '@/vm/research'
import type { RefVm } from '@/vm/types'

const props = defineProps<{
  view: ResearchViewVm
  messageId: number
  /** The citation open in this reply, as `findingKey/sourceNumber`; null when none is. */
  openCite: string | null
  /** The reply the top line links to, or null when that message is not loaded. */
  jump: { messageId: number; question: string } | null
  /** Clock for the read times, injected by tests; production reads the wall clock. */
  now?: () => Date
}>()

const emit = defineEmits<{
  /** Open one citation, or pass null to close the open one. */
  cite: [key: string | null]
  /** Go to the reply this one continues or uses. */
  jump: [messageId: number]
  /** Read more sources of this investigation: a new run that retrieves. */
  readMore: [recordRequestId: string, ref?: RefVm]
  /** Re-answer from saved evidence; nothing is fetched. */
  reanswer: [recordRequestId: string, ref?: RefVm]
  /** Stage a question about this saved record, with the entry it is about. */
  askRecord: [recordRequestId: string, ref: RefVm]
}>()

/** Text with backticked spans as `code` nodes; none of it is parsed as HTML. */
const TextSegs = (props: { text: string }) =>
  h(
    'span',
    textSegments(props.text).map((segment) =>
      segment.kind === 'code'
        ? h('code', segment.text)
        : segment.kind === 'strong'
          ? h('strong', segment.text)
          : segment.text,
    ),
  )

const section = ref<HTMLElement | null>(null)

const lang = computed(() => props.view.lang)

/** Documented findings, then estimates; a block with nothing in it is left out. */
const blocks = computed(() =>
  (
    [
      { key: 'doc', estimate: false, items: props.view.documented },
      { key: 'est', estimate: true, items: props.view.estimates },
    ] as { key: string; estimate: boolean; items: ResearchFindingVm[] }[]
  ).filter((block) => block.items.length > 0),
)

/** The sources start open only when there is no answer to read. */
const open = ref({ src: props.view.summary === null, lim: false })

const sectionLabel = computed(() => {
  const target = props.view.ref
  const name = t(lang.value, 'researchNoun')
  return target === null ? name : `${name}: d${target.digestId} #${target.rank}`
})

/** What the top line says about the reply this one continues or uses; empty when it stands alone. */
const jumpLabel = computed(() => {
  if (props.view.ask) {
    return props.jump === null
      ? t(lang.value, 'researchUsesEarlier')
      : t(lang.value, 'researchUses', { q: props.jump.question })
  }
  return props.view.continuesMessageId === null ? '' : t(lang.value, 'researchCont')
})

const showTop = computed(
  () => props.view.saved || props.view.continuesMessageId !== null || props.view.ask,
)

const evidenceLabel = computed(() => {
  if (props.view.evidenceAt === null) {
    return ''
  }
  return readTimeLabel(props.view.evidenceAt, props.now?.() ?? new Date(), lang.value, 'evidence')
})

/** The passage panel a finding shows: at most one, for the citation that is open. */
interface OpenPanel {
  key: string
  number: number
  source: ResearchSourceVm
  passages: string[]
}

function citeKey(finding: ResearchFindingVm, number: number): string {
  return `${finding.key}/${number}`
}

function panelsOf(finding: ResearchFindingVm): OpenPanel[] {
  for (const cite of finding.citations) {
    const key = citeKey(finding, cite.number)
    if (props.openCite !== key) {
      continue
    }
    const source = props.view.sources.find((item) => item.number === cite.number)
    return source === undefined
      ? []
      : [{ key, number: cite.number, source, passages: cite.passages }]
  }
  return []
}

function isOpen(finding: ResearchFindingVm, number: number): boolean {
  return props.openCite === citeKey(finding, number)
}

function citeLabel(number: number): string {
  const source = props.view.sources.find((item) => item.number === number)
  const host = source === undefined ? '' : `${source.hostPath.head}${source.hostPath.tail}`
  return t(lang.value, 'researchCite', { n: number, host })
}

function panelReadLabel(source: ResearchSourceVm): string {
  if (source.readAt === null) {
    return ''
  }
  return readTimeLabel(source.readAt, props.now?.() ?? new Date(), lang.value, readTimeKindOf(source))
}

/** Closing puts the reader back on the citation they opened, wherever they were in the panel. */
function close(key: string): void {
  emit('cite', null)
  section.value?.querySelector<HTMLElement>(`[data-ck="${key}"]`)?.focus()
}

function toggle(finding: ResearchFindingVm, cite: ResearchCitationVm): void {
  const key = citeKey(finding, cite.number)
  if (props.openCite === key) {
    close(key)
    return
  }
  emit('cite', key)
  void nextTick(() => {
    section.value
      ?.querySelector<HTMLElement>('[data-od-id="citation-passage"]')
      ?.scrollIntoView?.({ block: 'nearest' })
  })
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Escape' || props.openCite === null) {
    return
  }
  // The shell closes its overlays on Escape; an open passage takes the key first.
  event.stopPropagation()
  close(props.openCite)
}
</script>

<template>
  <section
    ref="section"
    class="section ra"
    tabindex="-1"
    :aria-label="sectionLabel"
    :lang="lang === 'zh-CN' ? 'zh-Hans' : 'en'"
    :data-od-id="props.view.saved ? 'saved-research-answer' : 'research-answer'"
    @keydown="onKeydown"
  >
    <div
      v-if="showTop"
      class="ra-top"
      :data-od-id="props.view.saved ? 'saved-evidence-line' : undefined"
    >
      <b v-if="props.view.saved">
        <AppIcon name="archive" />{{ t(lang, 'researchFromSaved') }}
      </b>
      <a
        v-if="jumpLabel && props.jump"
        href="#"
        data-od-id="research-jump"
        @click.prevent="emit('jump', props.jump.messageId)"
      >
        {{ jumpLabel }}
      </a>
      <span v-else-if="jumpLabel">{{ jumpLabel }}</span>
      <span v-if="props.view.saved && evidenceLabel">{{ evidenceLabel }}</span>
    </div>

    <div class="ra-body">
      <div class="ra-sum">
        <div v-if="props.view.summary === null">
          <span class="ra-badge">{{ t(lang, 'researchApp') }}</span>
        </div>
        <p>
          <TextSegs :text="props.view.summary ?? props.view.applicationSummary ?? ''" />
        </p>
      </div>

      <div
        v-for="block in blocks"
        :key="block.key"
        :class="{ 'ra-est': block.estimate }"
        :data-od-id="block.estimate ? 'research-estimates' : 'research-documented'"
      >
        <h3>{{ t(lang, block.estimate ? 'researchEst' : 'researchDoc') }}</h3>
        <ul class="ra-list">
          <li v-for="finding in block.items" :key="finding.key">
            <p>
              <span v-if="block.estimate" class="ra-badge">{{
                t(lang, 'researchEstBadge')
              }}</span>
              <TextSegs :text="finding.claim" />
              <button
                v-for="cite in finding.citations"
                :key="cite.number"
                type="button"
                class="cite"
                :data-ck="citeKey(finding, cite.number)"
                :aria-expanded="isOpen(finding, cite.number)"
                :aria-controls="isOpen(finding, cite.number) ? `cite-${props.messageId}` : undefined"
                :aria-label="citeLabel(cite.number)"
                :data-od-id="`citation-${finding.key}-${cite.number}`"
                @click="toggle(finding, cite)"
              >
                [{{ cite.number }}]
              </button>
            </p>
            <div v-if="block.estimate && finding.assumptions.length > 0" class="ra-ass">
              <b>{{ t(lang, 'researchAssumes') }}</b>
              <ul>
                <li v-for="(assumption, index) in finding.assumptions" :key="index">
                  <TextSegs :text="assumption" />
                </li>
              </ul>
            </div>
            <template v-for="panel in panelsOf(finding)" :key="panel.key">
              <div
                :id="`cite-${props.messageId}`"
                class="cite-panel fade-in"
                role="group"
                :aria-label="t(lang, 'researchPassage', { n: panel.number })"
                data-od-id="citation-passage"
              >
                <div class="cite-head">
                  <b>
                    <span class="cn">[{{ panel.number }}]</span>
                    <span class="hp" :title="panel.source.url"
                      ><span class="hp-a">{{ panel.source.hostPath.head }}</span
                      ><span class="hp-b">{{ panel.source.hostPath.tail }}</span></span
                    >
                  </b>
                  <button
                    type="button"
                    class="icon-btn"
                    :aria-label="t(lang, 'researchClosePassage')"
                    data-od-id="citation-close"
                    @click="close(panel.key)"
                  >
                    <AppIcon name="close" />
                  </button>
                </div>
                <blockquote v-for="(passage, index) in panel.passages" :key="index">
                  <p v-for="(paragraph, pIndex) in textParagraphs(passage)" :key="pIndex">
                    <TextSegs :text="paragraph" />
                  </p>
                </blockquote>
                <div class="cite-meta">
                  <span v-if="panel.source.relationship">{{
                    sourceRelationshipLabel(panel.source.relationship, lang)
                  }}</span>
                  <span v-if="panelReadLabel(panel.source)">{{
                    panelReadLabel(panel.source)
                  }}</span>
                  <span v-if="panel.source.status === 'part'">{{ t(lang, 'researchStPart') }}</span>
                  <a
                    v-if="panel.source.linkable"
                    class="ext"
                    :href="panel.source.url"
                    target="_blank"
                    rel="noopener"
                    data-od-id="citation-open-page"
                  >
                    {{ t(lang, 'researchOpenPage') }}<AppIcon name="ext" />
                  </a>
                </div>
              </div>
            </template>
          </li>
        </ul>
      </div>

      <div v-if="props.view.qualifications.length > 0" data-od-id="research-qualifications">
        <h3>{{ t(lang, 'researchQual') }}</h3>
        <ul class="ra-list">
          <li v-for="(qualification, index) in props.view.qualifications" :key="index">
            <p><TextSegs :text="qualification" /></p>
          </li>
        </ul>
      </div>

      <div
        v-if="props.view.unresolvedGap"
        class="ra-gap"
        role="note"
        data-od-id="research-unresolved"
      >
        <AppIcon name="info" />
        <div>
          <h3>{{ t(lang, 'researchGap') }}</h3>
          <p><TextSegs :text="props.view.unresolvedGap" /></p>
        </div>
      </div>
    </div>

    <div class="ra-disc">
      <button
        type="button"
        class="ra-tog"
        :aria-expanded="open.src"
        :aria-controls="`src-${props.messageId}`"
        data-od-id="research-sources-toggle"
        @click="open.src = !open.src"
      >
        <AppIcon name="chev" />
        <span>{{ t(lang, 'researchSrc') }}</span>
        <span v-if="props.view.sourceCountLine" class="sum">{{
          props.view.sourceCountLine
        }}</span>
      </button>
      <div :id="`src-${props.messageId}`" class="ra-panel" :hidden="!open.src">
        <ResearchSources :sources="props.view.sources" :lang="lang" :now="props.now" />
      </div>
    </div>

    <div v-if="props.view.limitations.length > 0" class="ra-disc">
      <button
        type="button"
        class="ra-tog"
        :aria-expanded="open.lim"
        :aria-controls="`lim-${props.messageId}`"
        data-od-id="research-limitations-toggle"
        @click="open.lim = !open.lim"
      >
        <AppIcon name="chev" />
        <span>{{ t(lang, 'researchLim') }}</span>
      </button>
      <div :id="`lim-${props.messageId}`" class="ra-panel" :hidden="!open.lim">
        <ul class="ra-list">
          <li v-for="(limitation, index) in props.view.limitations" :key="index">
            <TextSegs :text="limitation" />
          </li>
        </ul>
      </div>
    </div>

    <div class="ra-foot">
      <p v-if="props.view.stopLine" class="stop" data-od-id="research-stop-line">
        {{ props.view.stopLine }}
      </p>
      <div v-if="props.view.continuationAvailable" class="ra-acts">
        <div class="ra-act">
          <button
            type="button"
            class="btn btn-sm btn-primary"
            :aria-describedby="`mh-${props.messageId}`"
            data-od-id="research-read-more"
            @click="emit('readMore', props.view.recordRequestId, props.view.ref ?? undefined)"
          >
            <AppIcon name="book" />{{ t(lang, 'readMoreAction') }}
          </button>
          <p :id="`mh-${props.messageId}`" class="help">{{ t(lang, 'researchMoreHelp') }}</p>
        </div>
        <div class="ra-act">
          <button
            type="button"
            class="btn btn-sm"
            :aria-describedby="`rh-${props.messageId}`"
            data-od-id="research-reanswer"
            @click="emit('reanswer', props.view.recordRequestId, props.view.ref ?? undefined)"
          >
            <AppIcon name="archive" />{{ t(lang, 'reanswerAction') }}
          </button>
          <p :id="`rh-${props.messageId}`" class="help">{{ t(lang, 'researchReanswerHelp') }}</p>
        </div>
      </div>
      <div v-if="props.view.ref" class="entry-foot">
        <button
          type="button"
          class="link-btn"
          data-od-id="research-ask-saved"
          @click="emit('askRecord', props.view.recordRequestId, props.view.ref)"
        >
          <AppIcon name="archive" />{{
            t(lang, props.view.ask ? 'researchAskOther' : 'researchAskSaved')
          }}
        </button>
      </div>
    </div>
  </section>
</template>
