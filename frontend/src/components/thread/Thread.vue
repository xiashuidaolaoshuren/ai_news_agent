<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import CancelledReply from '@/components/thread/CancelledReply.vue'
import ResearchUnavailable from '@/components/research/ResearchUnavailable.vue'
import CollectionFailed from '@/components/thread/CollectionFailed.vue'
import ConversationSkeleton from '@/components/thread/ConversationSkeleton.vue'
import DigestReply from '@/components/thread/DigestReply.vue'
import EmptyConversation from '@/components/thread/EmptyConversation.vue'
import LoadFailed from '@/components/thread/LoadFailed.vue'
import NoEligibleResults from '@/components/thread/NoEligibleResults.vue'
import FailedReply from '@/components/thread/FailedReply.vue'
import HoverPreview from '@/components/thread/HoverPreview.vue'
import InterruptedReply from '@/components/thread/InterruptedReply.vue'
import MarkdownReply from '@/components/thread/MarkdownReply.vue'
import RefChip from '@/components/thread/RefChip.vue'
import ResearchClarify from '@/components/research/ResearchClarify.vue'
import ResearchOffer from '@/components/research/ResearchOffer.vue'
import ResearchReply from '@/components/research/ResearchReply.vue'
import ResearchRunCard from '@/components/research/ResearchRunCard.vue'
import RunCard from '@/components/thread/RunCard.vue'
import SourceLogo from '@/components/thread/SourceLogo.vue'
import AppIcon from '@/components/ui/AppIcon.vue'
import { formatClock } from '@/components/thread/format'
import { installHoverPreviewListeners } from '@/lib/useHoverPreview'
import { prefersReducedMotion } from '@/lib/motion'
import { shouldStickToBottom } from '@/lib/scroll'
import { t, type LabelKey } from '@/i18n/labels'
import { PENDING_MESSAGE_ID, type OlderPageResult } from '@/stores/thread'
import type { MessageVm, RequestStateVm } from '@/vm'
import type { RepeatVm, ResearchOfferVm, ResearchRequestVm } from '@/vm/session'
import type { EntryKind } from '@/vm/types'
import type { DigestVm } from '@/vm/digest'
import type { CancelledVm, RunVm } from '@/vm/run'
import type { RefVm } from '@/vm/types'

const props = defineProps<{
  messages: MessageVm[]
  /** Rows the last reload brought in, which are the only transcript rows that animate. */
  freshIds?: number[]
  run?: RunVm | null
  cancelled?: CancelledVm | null
  alert?: RequestStateVm | null
  /** The digest a run has streamed and the backend has not persisted back yet. */
  liveDigest?: DigestVm | null
  /** True while the transcript has a page before the oldest row on screen. */
  canLoadOlder?: boolean
  loadingOlder?: boolean
  /** True while the conversation's first messages request is in flight. */
  loading?: boolean
  /** Set when that request failed. */
  loadError?: string | null
  /** Sources a no-results block can offer instead of the ones already checked. */
  catalog?: { name: string; label: string; kind: EntryKind | null }[]
  /**
   * Changes when the transcript is replaced. An off-page jump started for an older
   * value must not page or scroll after that.
   */
  transcriptGeneration?: number
  /** Load one earlier transcript page. The manual button still uses the emit. */
  loadOlder?: () => Promise<OlderPageResult>
  /** The scheduled digest Continue chat asked for, once its conversation is loaded. */
  focusDigest?: { digestId: number; token: number } | null
}>()

const emit = defineEmits<{
  deepdive: [ref: RefVm]
  ask: [ref: RefVm]
  research: [ref: RefVm]
  /** Read more sources of one saved investigation (a new run that retrieves). */
  readMore: [recordRequestId: string, ref?: RefVm]
  /** Re-answer from saved evidence; nothing is fetched. */
  reanswer: [recordRequestId: string, ref?: RefVm]
  /** Stage a question about one saved record, with the entry it is about. */
  askRecord: [recordRequestId: string, ref: RefVm]
  /** Send one subject from a pending research question. */
  chooseSubject: [text: string]
  /** Start the research an Ask reply offered. */
  researchOffer: [offer: ResearchOfferVm]
  suggest: [text: string]
  /** Run again; a reloaded row names its message so its own request is repeated. */
  runAgain: [messageId?: number]
  /** Try the same research again, from the row that reported it unavailable. */
  retryResearch: [messageId: number]
  /** Open the Keys tab on the model row. */
  openKeys: []
  /** Poll the request again after the reconnect attempts ran out. */
  retryPoll: []
  /** Ask for the page of messages before the oldest row on screen. */
  loadOlder: []
  /** Try the failed messages request again. */
  retryLoad: []
  /** Repeat a stored digest request, optionally on one replacement source. */
  repeat: [payload: RepeatVm & { replaceSource?: string }]
  /** The live reply finished typing itself out; the transcript can take over. */
  revealDone: []
  /** Continue or cancel a pending large Juya request. */
  confirmJuya: [payload: { messageId: number; action: 'continue' | 'cancel' }]
  /** Open one source's section in Settings, from a connector warning. */
  openSettings: [name: string]
  /** The requested scheduled digest has been dealt with; `found` when it took focus. */
  focused: [found: boolean]
}>()

/**
 * A cancelled reply loaded from the transcript carries no live source counts and
 * no client clock, so only its copy is known.
 */
/** A reloaded cancelled row, with the research copy when its request was research. */
function persistedCancelled(message: MessageVm): CancelledVm {
  const request = message.researchRequest
  if (request === undefined) {
    return PERSISTED_CANCELLED
  }
  return {
    ...PERSISTED_CANCELLED,
    research: { saved: !request.retrieves, lang: request.ref.lang ?? 'en' },
  }
}

/**
 * The scope a sent research message's chip shows: what its request did. A plain
 * Ask or deep dive has no request, so it keeps the plain reference chip.
 */
function sentChipScope(
  request: ResearchRequestVm | undefined,
): 'research' | 'more' | 'record' | undefined {
  if (request === undefined) {
    return undefined
  }
  if (request.kind === 'research') {
    return 'research'
  }
  if (request.kind === 'read_more' || (request.kind === 'continuation' && request.retrieves)) {
    return 'more'
  }
  if (request.kind === 'reanswer' || request.kind === 'saved_question' || request.kind === 'continuation') {
    return 'record'
  }
  return undefined
}

const PERSISTED_CANCELLED: CancelledVm = {
  mode: 'digest',
  at: null,
  done: null,
  total: null,
}

/** How long the swap tween may run before its inline styles are dropped anyway. */
const SWAP_SETTLE_MS = 400

const thread = ref<HTMLElement | null>(null)
const liveSlot = ref<HTMLElement | null>(null)
let uninstall: (() => void) | null = null
let swapTimer: number | null = null
let swapFrom: number | null = null
/** Timeout for clearing `.hl` when reduced motion hides animationend. */
let hlClearTimer: number | null = null
const FLASH_MS = 1200
let schedClearTimer: number | null = null
let handledFocus: number | null = null

/**
 * True while the reader is at the end of the transcript, so new content may follow
 * them. Scrolling away parks it until they come back or send again.
 */
const stick = ref(true)

/** The visible source kinds, in catalog order, for the empty-state orbit. */
const orbitKinds = computed<EntryKind[]>(() =>
  (props.catalog ?? [])
    .map((source) => source.kind)
    .filter((kind): kind is EntryKind => kind !== null),
)

/** The end of the transcript moved, so this decides whether the reader moves too. */
const arrival = computed(() => ({
  count: props.messages.length,
  firstId: props.messages[0]?.id ?? null,
  lastId: props.messages.at(-1)?.id ?? null,
  live:
    props.run !== null ||
    props.liveDigest !== null ||
    props.cancelled !== null ||
    props.alert !== null,
  pending: props.messages.some((message) => message.id === PENDING_MESSAGE_ID),
}))

function onScroll(): void {
  const element = thread.value
  if (element !== null) {
    stick.value = shouldStickToBottom(element)
  }
}

function scrollToLatest(): void {
  const element = thread.value
  if (element === null) {
    return
  }
  element.scrollTop = element.scrollHeight
  stick.value = true
}

function dataRefAttr(refVm: RefVm): string {
  return `d${refVm.digestId}-${refVm.rank}`
}

/**
 * The Related chip a deep-dive reply shows. It points at the entry it discusses,
 * exactly as the digest row emits it.
 */
function cardRelatedRef(replyRef: RefVm, rank: number): RefVm {
  return { ...replyRef, rank, title: `#${rank}` }
}

/** The digest row named by a ref, never a reply link that carries the same key. */
function entryRow(refVm: RefVm): HTMLElement | null {
  const root = thread.value
  if (root === null) {
    return null
  }
  return root.querySelector<HTMLElement>(
    `.entry[data-ref="${dataRefAttr(refVm)}"], .hf-row[data-ref="${dataRefAttr(refVm)}"]`,
  )
}

/** Scroll an element into view and flash it. A tall card starts at its top. */
function reveal(el: HTMLElement, block: ScrollLogicalPosition = 'center'): void {
  el.scrollIntoView({ block, behavior: 'smooth' })
  el.classList.add('hl')
  if (hlClearTimer !== null) {
    window.clearTimeout(hlClearTimer)
    hlClearTimer = null
  }
  if (prefersReducedMotion()) {
    hlClearTimer = window.setTimeout(() => {
      el.classList.remove('hl')
      hlClearTimer = null
    }, FLASH_MS)
    return
  }
  const onEnd = (event: AnimationEvent): void => {
    if (event.animationName !== 'flash') {
      return
    }
    el.removeEventListener('animationend', onEnd)
    el.classList.remove('hl')
  }
  el.addEventListener('animationend', onEnd)
}

/**
 * Scroll an entry into view and flash it. Uses `data-ref` on rows; related navigations
 * emit from digest children with the same key shape.
 */
function gotoRef(refVm: RefVm): void {
  const root = thread.value
  if (root === null) {
    return
  }
  const el = root.querySelector<HTMLElement>(`[data-ref="${dataRefAttr(refVm)}"]`)
  if (el === null) {
    return
  }
  reveal(el)
}

const relatedJump = ref<{ messageId: number; text: string } | null>(null)
let relatedAttempt = 0

/** The deep-dive chip can page backward before jumping to the exact digest row. */
async function gotoRelatedEntry(messageId: number, refVm: RefVm): Promise<void> {
  const attempt = ++relatedAttempt
  const generation = props.transcriptGeneration
  const current = () => attempt === relatedAttempt && generation === props.transcriptGeneration
  const showStatus = (label: LabelKey): void => {
    relatedJump.value = { messageId, text: t(refVm.lang ?? 'en', label) }
  }
  relatedJump.value = null
  const loadedRow = entryRow(refVm)
  if (loadedRow !== null) {
    reveal(loadedRow)
    return
  }
  if (props.loadOlder === undefined) {
    return
  }

  showStatus('relatedLoading')
  const seen = new Set<string>()
  while (current()) {
    const page = await props.loadOlder()
    if (!current()) {
      return
    }
    // Let Vue render the prepend, then let the arrival watcher restore its anchor.
    await nextTick()
    await nextTick()
    if (!current()) {
      return
    }
    const row = entryRow(refVm)
    if (row !== null) {
      relatedJump.value = null
      reveal(row)
      return
    }
    if (page.status === 'exhausted' || (page.status === 'loaded' && page.nextCursor === null)) {
      showStatus('relatedUnavailable')
      return
    }
    if (page.status !== 'loaded') {
      showStatus('relatedRetry')
      return
    }
    seen.add(page.requestedCursor)
    if (page.nextCursor !== null && seen.has(page.nextCursor)) {
      showStatus('relatedRetry')
      return
    }
  }
}

/** A later digest in the transcript than this row, so it is no longer the latest. */
function hasNewerDigest(message: MessageVm): boolean {
  if (message.digest?.schedule === undefined) {
    return false
  }
  if (props.liveDigest) {
    return true
  }
  const index = props.messages.findIndex((item) => item.id === message.id)
  return props.messages.slice(index + 1).some((item) => item.kind === 'digest')
}

function flashSections(target: HTMLElement): void {
  const sections = target.querySelectorAll('.section')
  sections.forEach((section) => section.classList.add('hl'))
  if (schedClearTimer !== null) {
    window.clearTimeout(schedClearTimer)
  }
  schedClearTimer = window.setTimeout(() => {
    sections.forEach((section) => section.classList.remove('hl'))
    schedClearTimer = null
  }, FLASH_MS)
}

/**
 * Bring the requested scheduled digest into view and mark it, paging back for it if
 * needed. While it is still the latest digest the newest content already shows it.
 * The jump is instant: the reader is arriving, not travelling.
 */
async function focusScheduledDigest(): Promise<void> {
  const focus = props.focusDigest
  if (
    !focus ||
    focus.token === handledFocus ||
    props.loading === true ||
    props.messages.length === 0
  ) {
    return
  }
  handledFocus = focus.token
  const generation = props.transcriptGeneration
  const current = () => handledFocus === focus.token && generation === props.transcriptGeneration
  const find = () =>
    thread.value?.querySelector<HTMLElement>(`[data-scheduled-digest="${focus.digestId}"]`) ?? null
  // Let the rows render, and let the arrival watcher finish its own scroll first.
  await nextTick()
  await nextTick()
  let target = find()
  const seen = new Set<string>()
  while (current() && target === null && props.loadOlder !== undefined) {
    const page = await props.loadOlder()
    await nextTick()
    await nextTick()
    target = find()
    if (page.status !== 'loaded' || page.nextCursor === null || seen.has(page.nextCursor)) {
      break
    }
    seen.add(page.nextCursor)
  }
  if (!current()) {
    return
  }
  if (target?.dataset.odId === 'scheduled-digest-highlight') {
    stick.value = false
    // Scroll the whole digest, so its header shows with the highlighted section.
    const header = target.closest<HTMLElement>('.digest-reply') ?? target
    header.scrollIntoView({ block: 'start', behavior: 'auto' })
    flashSections(target)
  } else if (target !== null && !isOnScreen(target)) {
    // Focus the reader cannot see is worse than none; the composer takes it instead.
    target = null
  }
  target?.focus({ preventScroll: true })
  emit('focused', target !== null)
}

/** Whether any of this row shows in the transcript. Without layout there is nothing to judge. */
function isOnScreen(target: HTMLElement): boolean {
  const box = thread.value?.getBoundingClientRect()
  const rect = target.getBoundingClientRect()
  if (box === undefined || box.height <= 0 || rect.height <= 0) {
    return true
  }
  return rect.bottom > box.top && rect.top < box.bottom
}

/** The one passage open in the whole thread, as the reply it belongs to and its key. */
const openCite = ref<{ messageId: number; key: string } | null>(null)

function setCite(messageId: number, key: string | null): void {
  openCite.value = key === null ? null : { messageId, key }
}

function openCiteKey(messageId: number): string | null {
  return openCite.value?.messageId === messageId ? openCite.value.key : null
}

/**
 * The loaded reply a research reply continues or uses, or null when it is not on
 * screen. A saved question names no message, so it finds the research that shares
 * its record; its label quotes that research's question.
 */
function jumpTarget(message: MessageVm): { messageId: number; question: string } | null {
  const view = message.researchView
  if (view === undefined) {
    return null
  }
  if (view.continuesMessageId !== null) {
    const continued = props.messages.some((item) => item.id === view.continuesMessageId)
    return continued ? { messageId: view.continuesMessageId, question: '' } : null
  }
  if (!view.ask) {
    return null
  }
  const used = props.messages.find(
    (item) =>
      item.id !== message.id &&
      item.researchView !== undefined &&
      !item.researchView.ask &&
      item.researchView.recordRequestId === view.recordRequestId,
  )
  return used === undefined
    ? null
    : { messageId: used.id, question: used.researchRequest?.question ?? '' }
}

/**
 * The first user message after this row. It answers a pending research question
 * and retires an offer, before the reload updates the API's `active` flags.
 */
function nextUserAfter(message: MessageVm): MessageVm | null {
  const index = props.messages.findIndex((item) => item.id === message.id)
  if (index < 0) {
    return null
  }
  return props.messages.slice(index + 1).find((item) => item.kind === 'user') ?? null
}

/** Scroll to a research reply and flash it; the section takes focus so the reader lands in it. */
function gotoMessage(messageId: number): void {
  const root = thread.value
  if (root === null) {
    return
  }
  const el = root.querySelector<HTMLElement>(`[data-message-id="${messageId}"]`)
  if (el === null) {
    return
  }
  reveal(el, 'start')
  el.querySelector<HTMLElement>('section.ra')?.focus({ preventScroll: true })
}

watch(
  () => props.transcriptGeneration,
  () => {
    relatedJump.value = null
    openCite.value = null
  },
)

/**
 * The transcript changed. A question the user just sent belongs in view whatever
 * they were reading; an earlier page must not move the row under their eye; and
 * another conversation opens at its newest content.
 */
watch(arrival, (next, previous) => {
  const element = thread.value
  if (element === null) {
    return
  }
  if (next.pending) {
    stick.value = true
  }
  const previousLast = previous?.lastId ?? null
  const swapped =
    previousLast !== null && !props.messages.some((message) => message.id === previousLast)
  if (swapped) {
    stick.value = true
  }
  if (previous !== undefined && next.firstId !== previous.firstId && !swapped) {
    // An earlier page arrived above: hold the row the reader is on in place.
    const fromEnd = element.scrollHeight - element.scrollTop
    void nextTick(() => {
      const box = thread.value
      if (box !== null) {
        box.scrollTop = box.scrollHeight - fromEnd
      }
    })
    return
  }
  if (stick.value) {
    void nextTick(scrollToLatest)
  }
})

watch(
  () => [props.focusDigest?.token, props.messages, props.loading] as const,
  () => void focusScheduledDigest(),
  { immediate: true, flush: 'post' },
)

/** The run label shows the `HH:MM` clock, while the card head carries the seconds. */
const runClock = computed(() => props.run?.startedAt?.slice(0, 5) ?? '')

/** A live arrival animates; a row that was already in the transcript does not. */
function isFresh(message: MessageVm): boolean {
  return props.freshIds?.includes(message.id) ?? false
}

/**
 * The cancelled alert replaces the run card in the same slot. The prototype
 * tweens the block from the old height to the new one so the swap does not jump.
 */
function playSwapTween(): void {
  const element = liveSlot.value
  const from = swapFrom
  swapFrom = null
  if (element === null || from === null || from === 0 || prefersReducedMotion()) {
    return
  }
  const to = element.offsetHeight
  if (to === from) {
    return
  }
  const clear = (): void => {
    if (swapTimer !== null) {
      window.clearTimeout(swapTimer)
      swapTimer = null
    }
    element.style.cssText = ''
  }
  element.style.height = `${from}px`
  element.style.overflow = 'hidden'
  // Read back so the starting height is committed before the transition begins.
  void element.offsetHeight
  element.style.transition = 'height var(--d3) var(--ease)'
  element.style.height = `${to}px`
  element.addEventListener('transitionend', clear, { once: true })
  swapTimer = window.setTimeout(clear, SWAP_SETTLE_MS)
}

watch(
  () => props.cancelled !== null,
  (cancelled) => {
    if (!cancelled) {
      return
    }
    swapFrom = liveSlot.value?.offsetHeight ?? null
    void nextTick(playSwapTween)
  },
)

/**
 * The composer's dock grows (a notice, a longer reply box) and the thread's bottom padding
 * grows with it, shrinking the content box. A reader at the end stays at the end.
 */
let growthObserver: ResizeObserver | null = null

onMounted(() => {
  if (thread.value !== null) {
    uninstall = installHoverPreviewListeners(thread.value)
    thread.value.addEventListener('scroll', onScroll, { passive: true })
    stick.value = shouldStickToBottom(thread.value)
    if (typeof ResizeObserver !== 'undefined') {
      growthObserver = new ResizeObserver(() => {
        if (stick.value) {
          scrollToLatest()
        }
      })
      growthObserver.observe(thread.value)
    }
  }
})

onUnmounted(() => {
  relatedAttempt += 1
  growthObserver?.disconnect()
  growthObserver = null
  thread.value?.removeEventListener('scroll', onScroll)
  uninstall?.()
  uninstall = null
  if (swapTimer !== null) {
    window.clearTimeout(swapTimer)
    swapTimer = null
  }
  if (hlClearTimer !== null) {
    window.clearTimeout(hlClearTimer)
    hlClearTimer = null
  }
  if (schedClearTimer !== null) {
    window.clearTimeout(schedClearTimer)
    schedClearTimer = null
  }
  handledFocus = null
})

defineExpose({ gotoRef })
</script>

<template>
  <div ref="thread" class="thread">
    <div class="thread-inner">
      <div v-if="props.canLoadOlder" class="thread-more">
        <button
          type="button"
          class="btn btn-sm btn-ghost"
          data-od-id="load-older"
          :disabled="props.loadingOlder === true"
          @click="emit('loadOlder')"
        >
          <AppIcon name="load" :class="{ spin: props.loadingOlder === true }" />
          Load earlier messages
        </button>
      </div>
      <ConversationSkeleton
        v-if="props.loading === true && props.messages.length === 0"
      />
      <LoadFailed
        v-else-if="props.loadError && props.messages.length === 0"
        @retry="emit('retryLoad')"
      />
      <EmptyConversation
        v-else-if="
          props.messages.length === 0 &&
          !props.run &&
          !props.cancelled &&
          !props.alert &&
          !props.liveDigest
        "
        :kinds="orbitKinds"
        @suggest="emit('suggest', $event)"
      />
      <template v-for="message in props.messages" :key="message.id">
        <div
          v-if="message.kind === 'user'"
          class="msg-user"
          :class="{ rise: message.id === PENDING_MESSAGE_ID }"
          data-od-id="user-message"
        >
          <RefChip
            v-if="message.ref"
            :ref-vm="message.ref"
            od-id="message-ref-chip"
            :scope="sentChipScope(message.researchRequest)"
          />
          <div class="bubble">{{ message.text }}</div>
          <div v-if="message.chips" class="req-meta" data-od-id="user-message-meta">
            <span
              v-for="source in message.chips.sources"
              :key="source.kind"
              class="chip"
            >
              <SourceLogo :kind="source.kind" />{{ source.label }}
            </span>
            <span v-if="message.chips.perSource !== null" class="chip mono">{{
              message.chips.perSource
            }}/source</span>
          </div>
        </div>

        <div
          v-if="message.juyaConfirm"
          class="msg-ai"
          data-od-id="juya-confirm-reply"
        >
          <div class="ai-label"><b>Agent</b></div>
          <section
            class="section"
            role="group"
            :aria-labelledby="`cf-${message.id}`"
            data-od-id="juya-all-confirm"
          >
            <div class="section-head">
              <span class="tile"><SourceLogo kind="juya" /></span>
              <h3 :id="`cf-${message.id}`">Confirm a large Juya request</h3>
              <span class="sub">AI 早报 {{ message.juyaConfirm.issue }} · No. {{ message.juyaConfirm.issueNumber }}</span>
            </div>
            <div class="set-body">
              <p style="margin: 0">
                This request would include
                <b class="num">{{ message.juyaConfirm.storyCount }} stories</b>
                from 橘鸦 AI 早报 <b>{{ message.juyaConfirm.issue }}</b>, issue
                {{ message.juyaConfirm.issueNumber }}. Requests over 20 stories need your
                confirmation before the digest is written.
              </p>
              <p class="help">
                Juya is set to All in Settings. Cancel to edit the request, or set a number for
                Juya in Settings.
              </p>
              <div class="seg" style="justify-content: flex-end">
                <button
                  type="button"
                  class="btn btn-sm"
                  data-od-id="juya-confirm-cancel"
                  @click="emit('confirmJuya', { messageId: message.id, action: 'cancel' })"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  class="btn btn-sm btn-primary"
                  data-od-id="juya-confirm-continue"
                  @click="emit('confirmJuya', { messageId: message.id, action: 'continue' })"
                >
                  Continue
                </button>
              </div>
            </div>
          </section>
        </div>

        <!-- The confirmation is its own agent message, as the prototype renders it,
             so it is not nested in the user bubble. -->
        <div
          v-else-if="message.kind !== 'user'"
          class="msg-ai"
          :class="{ 'fade-in': isFresh(message) && message.kind !== 'digest' }"
          :data-message-id="message.id"
          :data-od-id="message.kind === 'digest' ? 'digest-reply' : undefined"
        >
          <div class="ai-label">
            <b>Agent</b>
            <span v-if="formatClock(message.createdAt)" class="mono">{{
              formatClock(message.createdAt)
            }}</span>
            <a
              v-if="message.replyRef"
              href="#"
              class="re"
              data-od-id="reply-ref-link"
              :data-ref="dataRefAttr(message.replyRef)"
              :aria-label="`In reply to d${message.replyRef.digestId} #${message.replyRef.rank}`"
              @click.prevent="gotoRef(message.replyRef)"
            >
              re: #{{ message.replyRef.rank }}
            </a>
          </div>
          <DigestReply
            v-if="message.kind === 'digest' && message.digest"
            :digest="message.digest"
            :animate="isFresh(message)"
            :repeat="message.repeat ?? null"
            :newer-exists="hasNewerDigest(message)"
            research
            @deepdive="emit('deepdive', $event)"
            @ask="emit('ask', $event)"
            @research="emit('research', $event)"
            @goto-related="gotoRef($event)"
            @repeat="emit('repeat', $event)"
            @open-settings="emit('openSettings', $event)"
          />
          <NoEligibleResults
            v-else-if="message.kind === 'noresults' && message.collection"
            :collection="message.collection"
            :repeat="message.repeat ?? null"
            :catalog="props.catalog ?? []"
            @repeat="emit('repeat', $event)"
          />
          <CollectionFailed
            v-else-if="message.kind === 'collectfailed' && message.collection"
            :collection="message.collection"
            :repeat="message.repeat ?? null"
            @repeat="emit('repeat', $event)"
          />
          <CancelledReply
            v-else-if="message.kind === 'cancelled'"
            :cancelled="persistedCancelled(message)"
            @run-again="emit('runAgain', message.id)"
          />
          <FailedReply
            v-else-if="message.kind === 'failed' && message.alert"
            :state="message.alert"
            @run-again="emit('runAgain', message.id)"
          />
          <ResearchUnavailable
            v-else-if="message.unavailable"
            :reason="message.unavailable"
            :text="message.text"
            :lang="message.researchRequest?.ref.lang ?? 'en'"
            @retry="emit('retryResearch', message.id)"
            @open-keys="emit('openKeys')"
          />
          <ResearchReply
            v-else-if="message.researchView"
            :view="message.researchView"
            :message-id="message.id"
            :open-cite="openCiteKey(message.id)"
            :jump="jumpTarget(message)"
            @cite="setCite(message.id, $event)"
            @jump="gotoMessage"
            @read-more="(id, ref) => emit('readMore', id, ref)"
            @reanswer="(id, ref) => emit('reanswer', id, ref)"
            @ask-record="(id, ref) => emit('askRecord', id, ref)"
          />
          <ResearchClarify
            v-else-if="message.clarification"
            :clarification="message.clarification"
            :message-id="message.id"
            :next-user-text="nextUserAfter(message)?.text ?? null"
            @choose="(text) => emit('chooseSubject', text)"
          />
          <MarkdownReply v-else :text="message.text" />
          <ResearchOffer
            v-if="message.kind === 'markdown' && message.offer"
            :offer="message.offer"
            :answered="nextUserAfter(message) !== null"
            @start="emit('researchOffer', message.offer)"
          />
          <div
            v-if="message.replyRef && message.relatedRanks?.length"
            class="row-related"
          >
            <button
              v-for="relatedRank in message.relatedRanks"
              :key="`related-${relatedRank}`"
              type="button"
              class="chip rel-chip"
              :data-od-id="`related-reply-${relatedRank}`"
              :aria-label="`Related: entry #${relatedRank} names the same model`"
              @click="gotoRelatedEntry(message.id, cardRelatedRef(message.replyRef, relatedRank))"
            >
              Related: #{{ relatedRank }}
            </button>
            <p
              v-if="relatedJump?.messageId === message.id"
              class="related-jump"
              role="status"
              data-od-id="related-jump-status"
            >
              {{ relatedJump.text }}
            </p>
          </div>
        </div>
      </template>

      <div
        v-if="props.alert || props.cancelled || props.run || props.liveDigest"
        ref="liveSlot"
        class="live-slot"
      >
        <div v-if="props.alert" class="msg-ai fade-in">
          <div class="ai-label">
            <b>Agent</b>
          </div>
          <FailedReply
            v-if="props.alert.kind === 'failed'"
            :state="props.alert"
            @run-again="emit('runAgain')"
            @retry-poll="emit('retryPoll')"
          />
          <InterruptedReply v-else :state="props.alert" @run-again="emit('runAgain')" />
        </div>

        <div v-else-if="props.cancelled" class="msg-ai fade-in">
          <div class="ai-label">
            <b>Agent</b>
          </div>
          <CancelledReply :cancelled="props.cancelled" @run-again="emit('runAgain')" />
        </div>

        <div
          v-else-if="props.liveDigest"
          class="msg-ai"
          data-od-id="digest-reply"
        >
          <div class="ai-label">
            <b>Agent</b>
          </div>
          <DigestReply
            :digest="props.liveDigest"
            animate
            research
            @deepdive="emit('deepdive', $event)"
            @ask="emit('ask', $event)"
            @research="emit('research', $event)"
            @goto-related="gotoRef($event)"
            @open-settings="emit('openSettings', $event)"
          />
        </div>

        <template v-else-if="props.run">
          <div class="msg-ai fade-in">
            <div class="ai-label">
              <b>Agent</b>
              <span v-if="runClock" class="mono">{{ runClock }}</span>
            </div>
            <MarkdownReply
              v-if="props.run.mode === 'followup'"
              :text="props.run.streamText"
              streaming
              :ended="props.run.ended"
              @revealed="emit('revealDone')"
            />
            <ResearchRunCard v-else-if="props.run.mode === 'research'" :run="props.run" />
            <RunCard v-else :run="props.run" />
          </div>
        </template>
      </div>
    </div>
    <HoverPreview />
    <button
      v-if="!stick"
      type="button"
      class="btn btn-sm jump-latest"
      data-od-id="jump-to-latest"
      @click="scrollToLatest()"
    >
      <AppIcon name="down" />Jump to latest
    </button>
  </div>
</template>
