import { flushPromises } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { ref, shallowRef } from 'vue'

import type { PostMessageBody, SessionOut, SessionPatch } from '@/api/generated/types.gen'
import type { RequestLifecycle, RequestSnapshot } from '@/api/lifecycle'
import { SseHttpError } from '@/api/sse'
import { createComposerController, type ComposerDeps } from '@/stores/composer'
import { PREFS_FAILED, TEXT_REQUIRED, parseSources } from '@/vm/composer'
import type { ResearchRequestVm, SentSourcesInput } from '@/vm/session'
import type { RefVm } from '@/vm/types'

const CATALOG = parseSources({
  defaults: ['juya'],
  sources: [
    { name: 'juya', default: true, opt_in: false },
    { name: 'huggingface', default: false, opt_in: true },
    { name: 'github', default: false, opt_in: true },
    { name: 'zhihu', default: false, opt_in: true },
    { name: 'bilibili', default: false, opt_in: true },
  ],
})

function sessionOut(overrides: Partial<SessionOut> = {}): SessionOut {
  return {
    id: 's1',
    title: null,
    connector_names: null,
    items_per_source: null,
    created_at: '2026-10-01T20:00:00Z',
    updated_at: '2026-10-01T20:04:00Z',
    digest_count: 0,
    active_request_id: null,
    ...overrides,
  }
}

function idleSnapshot(): RequestSnapshot {
  return {
    state: 'idle',
    requestId: null,
    sessionId: null,
    userMessageId: null,
    intent: null,
    request: null,
    text: '',
    progress: [],
    digest: null,
    error: null,
    attempt: 0,
    nextDelayMs: null,
    blocked: null,
    terminalStatus: null,
  }
}

interface Harness {
  deps: ComposerDeps
  draft: ReturnType<typeof ref<string>>
  session: ReturnType<typeof shallowRef<SessionOut | null>>
  snapshot: ReturnType<typeof shallowRef<RequestSnapshot>>
  sends: { sessionId: string; body: PostMessageBody }[]
  patches: { sessionId: string; body: SessionPatch }[]
  applied: SessionOut[]
  cancelCount: { value: number }
  patchError: { value: string | null }
  marked: { text: string; sources: SentSourcesInput; ref?: RefVm | null; research?: ResearchRequestVm }[]
  discarded: { count: number }
}

/** Composer controller wired to spies, so no HTTP layer is involved. */
function makeComposer(overrides: Partial<ComposerDeps> = {}): Harness {
  const draft = ref('')
  const session = shallowRef<SessionOut | null>(sessionOut())
  const snapshot = shallowRef<RequestSnapshot>(idleSnapshot())
  const sends: Harness['sends'] = []
  const patches: Harness['patches'] = []
  const applied: SessionOut[] = []
  const cancelCount = { value: 0 }
  const patchError = { value: null as string | null }
  const marked: Harness['marked'] = []
  const discarded = { count: 0 }
  let ids = 0

  const lifecycle = {
    get state() {
      return snapshot.value
    },
    async send(sessionId: string, body: PostMessageBody): Promise<void> {
      sends.push({ sessionId, body })
    },
    async cancel(): Promise<void> {
      cancelCount.value += 1
    },
    async resume(): Promise<void> {},
    subscribe(): () => void {
      return () => {}
    },
  } as unknown as RequestLifecycle

  const deps: ComposerDeps = {
    // `GET /sources` omits a hidden name from `sources` and reports it in `hidden`.
    loadCatalog: async () => ({
      sources: CATALOG.filter((source) => source.name !== 'bilibili'),
      hidden: ['bilibili'],
    }),
    countsSeen: () => true,
    writeCountsSeen: () => {},
    loadFailed: () => false,
    confirmPending: () => false,
    session: () => session.value,
    draft,
    snapshot: () => snapshot.value,
    lifecycle,
    patchPrefs: async (sessionId, body) => {
      patches.push({ sessionId, body })
      if (patchError.value !== null) {
        throw new Error(patchError.value)
      }
      return sessionOut({
        id: sessionId,
        connector_names: body.connector_names ?? null,
        items_per_source: body.items_per_source ?? null,
      })
    },
    applySession: (next) => {
      applied.push(next)
    },
    runAgain: () => {},
    recovery: () => null,
    markUserSent: (text, sources, ref, research) => {
      marked.push({
        text,
        sources,
        ...(ref === undefined ? {} : { ref }),
        ...(research === undefined ? {} : { research }),
      })
    },
    discardPending: () => {
      discarded.count += 1
    },
    newId: () => {
      ids += 1
      return `req-${ids}`
    },
    ...overrides,
  }

  return {
    deps,
    draft,
    session,
    snapshot,
    sends,
    patches,
    applied,
    cancelCount,
    patchError,
    marked,
    discarded,
  }
}

async function ready(overrides: Partial<ComposerDeps> = {}) {
  const harness = makeComposer(overrides)
  const controller = createComposerController(harness.deps)
  await controller.load()
  return { ...harness, controller }
}

describe('composer send', () => {
  it('reports the failing rule and sends nothing', async () => {
    const { controller, sends, draft } = await ready()
    draft.value = '   '

    expect(await controller.send()).toBe(false)
    expect(controller.vm.value.errors).toEqual({ text: TEXT_REQUIRED })
    expect(sends).toEqual([])
  })

  it('sends the trimmed text with stories mode and a fresh request id', async () => {
    const { controller, sends, draft } = await ready()
    draft.value = '  What shipped this week?  '

    expect(await controller.send()).toBe(true)
    expect(sends).toEqual([
      {
        sessionId: 's1',
        body: {
          content: 'What shipped this week?',
          client_request_id: 'req-1',
          juya_item_mode: 'stories',
        },
      },
    ])
    expect(draft.value).toBe('')
    expect(controller.vm.value.errors).toEqual({})
  })

  it('uses a new client request id for every send', async () => {
    const { controller, sends, draft } = await ready()

    draft.value = 'What shipped this week?'
    await controller.send()
    draft.value = 'And what about agents?'
    await controller.send()

    expect(sends.map((item) => item.body.client_request_id)).toEqual(['req-1', 'req-2'])
  })

  it('hands the sent text and its sources to the thread so its bubble shows at once', async () => {
    const { controller, marked, draft } = await ready()
    await controller.toggleSource('github')
    draft.value = '  What shipped this week?  '

    controller.send()

    expect(marked).toEqual([
      {
        text: 'What shipped this week?',
        sources: { names: ['juya', 'github'], perSource: null },
      },
    ])
  })

  it('sends the session sources without a count of its own', async () => {
    const { controller, marked, draft } = await ready()
    draft.value = 'What shipped this week?'

    controller.send()

    expect(marked[0]?.sources).toEqual({ names: ['juya'], perSource: null })
  })
})

describe('composer source preferences', () => {
  it('keeps Bilibili out of the composer while it stays selectable in settings', async () => {
    const { controller } = await ready()

    expect(controller.vm.value.sources.map((source) => source.name)).not.toContain('bilibili')
    expect(controller.vm.value.sources.map((source) => source.name)).toContain('juya')
  })

  it('shows the visible defaults for a session that stores only a hidden source', async () => {
    const { controller, patches } = await ready({
      session: () => sessionOut({ connector_names: ['bilibili'] }),
    })

    expect(controller.selected.value).toEqual(['juya'])
    expect(patches).toEqual([])
  })

  it('drops only the hidden name from a mixed stored selection, without patching', async () => {
    const { controller, patches } = await ready({
      session: () => sessionOut({ connector_names: ['juya', 'bilibili'] }),
    })

    expect(controller.selected.value).toEqual(['juya'])
    expect(patches).toEqual([])
  })

  it('patches the session when a source is toggled', async () => {
    const { controller, patches, applied } = await ready()

    await controller.toggleSource('github')

    expect(patches).toEqual([
      {
        sessionId: 's1',
        body: { connector_names: ['juya', 'github'] },
      },
    ])
    expect(applied).toHaveLength(1)
  })

  it('keeps the toggle without patching when it would leave no source', async () => {
    const { controller, patches } = await ready()

    await controller.toggleSource('juya')

    expect(patches).toEqual([])
    expect(controller.vm.value.sources.filter((item) => item.checked)).toEqual([])
  })

  it('keeps the selection and reports the failure when the patch is refused', async () => {
    const { controller, patches, patchError } = await ready()
    patchError.value = 'Refused.'

    await controller.toggleSource('github')

    expect(patches).toHaveLength(1)
    expect(controller.selected.value).toEqual(['juya', 'github'])
    expect(controller.vm.value.errors.prefs).toBe(PREFS_FAILED)
  })
})

describe('composer busy and blocked', () => {
  it('disables the inputs and offers Cancel while a run is active', async () => {
    const { controller, snapshot } = await ready()

    snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }

    expect(controller.vm.value.busy).toBe(true)
    expect(controller.vm.value.notice).toBe('running')
  })

  it('shows the reconnect notice while polling a dropped stream', async () => {
    const { controller, snapshot } = await ready()

    snapshot.value = { ...idleSnapshot(), state: 'reconnecting', requestId: 'r1', attempt: 2 }

    expect(controller.vm.value.busy).toBe(true)
    expect(controller.vm.value.notice).toBe('reconnecting')
  })

  it('refuses a send during a run, keeps the draft, and shows the blocked notice', async () => {
    const { controller, snapshot, sends, draft } = await ready()
    draft.value = 'What shipped this week?'
    snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }

    expect(controller.send()).toBe(false)

    expect(sends).toEqual([])
    expect(controller.vm.value.busy).toBe(true)
    expect(controller.vm.value.notice).toBe('blocked')
    expect(draft.value).toBe('What shipped this week?')
  })

  it('keeps the composer usable when the server reports another request', async () => {
    const { controller, snapshot } = await ready()

    snapshot.value = { ...idleSnapshot(), blocked: 'session_busy' }

    expect(controller.vm.value.notice).toBe('blocked')
    expect(controller.vm.value.busy).toBe(false)
  })

  it('clears the blocked notice once the run ends', async () => {
    const { controller, snapshot, draft } = await ready()
    draft.value = 'What shipped this week?'
    snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }
    controller.send()

    snapshot.value = { ...idleSnapshot(), state: 'succeeded', requestId: 'r1' }

    expect(controller.vm.value.notice).toBe('none')
    expect(controller.vm.value.busy).toBe(false)
  })

  it('refuses a send while a Juya confirmation waits for an answer', async () => {
    const { controller, sends, draft } = await ready({ confirmPending: () => true })
    draft.value = 'Another question'

    expect(controller.send()).toBe(false)

    expect(sends).toEqual([])
    expect(controller.vm.value.confirmPending).toBe(true)
    expect(draft.value).toBe('Another question')
  })

  it('refuses a send when the transcript failed to load', async () => {
    const { controller, sends, draft } = await ready({ loadFailed: () => true })
    draft.value = 'What shipped this week?'

    expect(controller.send()).toBe(false)

    expect(sends).toEqual([])
    expect(controller.vm.value.loadFailed).toBe(true)
  })

  it('notes a cancelled confirmation until the next send', async () => {
    const { controller, draft } = await ready()

    controller.noteConfirmCancelled()

    expect(controller.vm.value.confirmCancelled).toBe(
      'Cancelled. No digest was written, and your request is back in the composer.',
    )

    draft.value = 'What shipped this week?'
    controller.send()

    expect(controller.vm.value.confirmCancelled).toBeNull()
  })

  it('cancels the running request', async () => {
    const { controller, snapshot, cancelCount } = await ready()
    snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }

    await controller.cancel()

    expect(cancelCount.value).toBe(1)
  })
})

describe('composer subject choice', () => {
  it('sends the chosen subject with no target, keeping the draft and the staged scope', async () => {
    const { controller, draft, sends, marked } = await ready()
    draft.value = 'scratch'
    controller.research({ digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })

    expect(controller.chooseSubject('Org/Model-7B')).toBe(true)

    expect(sends).toHaveLength(1)
    expect(sends[0]?.body).toMatchObject({ content: 'Org/Model-7B' })
    expect(sends[0]?.body.research_target).toBeUndefined()
    expect(sends[0]?.body.research_continuation_of).toBeUndefined()
    expect(sends[0]?.body.followup_target).toBeUndefined()
    expect(marked[0]).toEqual({
      text: 'Org/Model-7B',
      sources: { names: [], perSource: null },
    })
    expect(draft.value).toBe('scratch')
    expect(controller.vm.value.scope).toBe('research')
  })

  it('refuses a choice while busy or while a confirmation waits', async () => {
    const busy = await ready()
    busy.snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }

    expect(busy.controller.chooseSubject('Alpha')).toBe(false)

    expect(busy.sends).toEqual([])
    expect(busy.controller.vm.value.notice).toBe('blocked')

    const waiting = await ready({ confirmPending: () => true })

    expect(waiting.controller.chooseSubject('Alpha')).toBe(false)

    expect(waiting.sends).toEqual([])
    expect(waiting.controller.vm.value.confirmPending).toBe(true)
  })
})

describe('composer research offer', () => {
  it('starts the offered research with its target, keeping the draft and the staged scope', async () => {
    const { controller, draft, sends, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    draft.value = 'scratch'
    controller.research({ digestId: 2, rank: 1, title: 'Other' })

    expect(
      controller.researchOffer({ ref, question: 'Can it run?', active: true, lang: 'en' }),
    ).toBe(true)

    expect(sends).toHaveLength(1)
    expect(sends[0]?.body).toMatchObject({
      content: 'Can it run?',
      research_target: { digest_id: 15, display_rank: 3 },
    })
    expect(sends[0]?.body.research_continuation_of).toBeUndefined()
    expect(marked[0]).toMatchObject({
      text: 'Can it run?',
      ref,
      research: {
        kind: 'research',
        ref,
        question: 'Can it run?',
        retrieves: true,
        recordRequestId: null,
        continuationOf: null,
      },
    })
    expect(draft.value).toBe('scratch')
    expect(controller.vm.value.scope).toBe('research')
  })

  it('refuses an offer that is no longer live, and one while busy', async () => {
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const stale = await ready()

    expect(
      stale.controller.researchOffer({ ref, question: 'Can it run?', active: false, lang: 'en' }),
    ).toBe(false)

    expect(stale.sends).toEqual([])

    const busy = await ready()
    busy.snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }

    expect(
      busy.controller.researchOffer({ ref, question: 'Can it run?', active: true, lang: 'en' }),
    ).toBe(false)

    expect(busy.sends).toEqual([])
    expect(busy.controller.vm.value.notice).toBe('blocked')
  })
})

describe('composer text field', () => {
  it('takes the typed text and clears the text error once it is filled', async () => {
    const { controller, draft } = await ready()
    controller.send()
    expect(controller.vm.value.errors.text).toBe(TEXT_REQUIRED)

    controller.setText('What shipped this week?')

    expect(draft.value).toBe('What shipped this week?')
    expect(controller.vm.value.errors.text).toBeUndefined()
  })
})

describe('composer repeat', () => {
  it('repeats a stored request and blocks while a run is active', async () => {
    const { controller, sends, marked, snapshot } = await ready()

    expect(
      controller.repeat({
        userMessageId: 7,
        text: 'Run again · d15',
        sources: ['github'],
        perSource: 5,
        replaceSource: 'github',
      }),
    ).toBe(true)

    expect(sends).toEqual([
      {
        sessionId: 's1',
        body: {
          content: 'Run again · d15',
          client_request_id: 'req-1',
          juya_item_mode: 'stories',
          repeat_of_user_message_id: 7,
          replace_source: 'github',
        },
      },
    ])
    expect(marked).toEqual([
      {
        text: 'Run again · d15',
        sources: { names: ['github'], perSource: 5 },
      },
    ])

    snapshot.value = { ...idleSnapshot(), state: 'streaming', requestId: 'r1' }
    expect(
      controller.repeat({
        userMessageId: 8,
        text: 'again',
        sources: ['juya'],
        perSource: 5,
      }),
    ).toBe(false)
    expect(controller.vm.value.notice).toBe('blocked')
    expect(sends).toHaveLength(1)
  })

  it('says a stored request can no longer be repeated', async () => {
    const harness = makeComposer({
      lifecycle: {
        get state() {
          return idleSnapshot()
        },
        async send(): Promise<void> {
          throw new SseHttpError(400, 'repeat_resolution_missing', 'missing')
        },
        async cancel(): Promise<void> {},
        async resume(): Promise<void> {},
        subscribe(): () => void {
          return () => {}
        },
      } as unknown as RequestLifecycle,
    })
    const controller = createComposerController(harness.deps)
    await controller.load()

    controller.repeat({
      userMessageId: 7,
      text: 'Run again · d15',
      sources: ['github'],
      perSource: 5,
    })
    await Promise.resolve()

    expect(controller.vm.value.errors.send).toBe('That request can’t be repeated.')
  })
})

/** A lifecycle whose send is refused before the backend saves anything. */
function refusingLifecycle(error: unknown): RequestLifecycle {
  return {
    get state() {
      return idleSnapshot()
    },
    async send(): Promise<void> {
      throw error
    },
    async cancel(): Promise<void> {},
    async resume(): Promise<void> {},
    subscribe(): () => void {
      return () => {}
    },
  } as unknown as RequestLifecycle
}

/** A send that stays open until the test refuses it. */
function heldLifecycle(): { lifecycle: RequestLifecycle; refuse: () => void } {
  let refuse = (): void => {}
  const held = new Promise<void>((_resolve, reject) => {
    refuse = () => reject(new Error('network down'))
  })
  const lifecycle = Object.assign(refusingLifecycle(null), { send: () => held })
  return { lifecycle, refuse: () => refuse() }
}

describe('composer refused send', () => {
  it('drops the pending message of a send the backend refused', async () => {
    const { controller, draft, discarded } = await ready({
      lifecycle: refusingLifecycle(new Error('network down')),
    })
    draft.value = 'Still there?'

    controller.send()
    await flushPromises()

    expect(discarded.count).toBe(1)
  })

  it('puts the typed question and its chip back', async () => {
    const { controller, draft } = await ready({
      lifecycle: refusingLifecycle(new Error('network down')),
    })
    const entry: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    controller.askAbout(entry)
    draft.value = 'Still there?'

    controller.send()
    await flushPromises()

    expect(draft.value).toBe('Still there?')
    expect(controller.targetRef.value).toEqual(entry)
    expect(controller.draftScope.value).toBe('ask')
  })

  it('leaves what was typed while the send was open', async () => {
    const held = heldLifecycle()
    const { controller, draft } = await ready({ lifecycle: held.lifecycle })
    draft.value = 'Still there?'
    controller.send()
    draft.value = 'A newer question'

    held.refuse()
    await flushPromises()

    expect(draft.value).toBe('A newer question')
  })

  it('touches nothing once another conversation is open', async () => {
    const held = heldLifecycle()
    const { controller, draft, session, discarded } = await ready({ lifecycle: held.lifecycle })
    draft.value = 'Still there?'
    controller.send()
    session.value = sessionOut({ id: 's2' })

    held.refuse()
    await flushPromises()

    expect(draft.value).toBe('')
    expect(discarded.count).toBe(0)
    expect(controller.vm.value.errors).toEqual({})
  })

  it('undoes a send refused because the conversation is busy', async () => {
    const harness = makeComposer()
    const controller = createComposerController({
      ...harness.deps,
      lifecycle: Object.assign(refusingLifecycle(null), {
        async send(): Promise<void> {
          harness.snapshot.value = { ...idleSnapshot(), blocked: 'session_busy' }
        },
      }),
    })
    await controller.load()
    harness.draft.value = 'Still there?'

    controller.send()
    await flushPromises()

    expect(harness.discarded.count).toBe(1)
    expect(harness.draft.value).toBe('Still there?')
  })
})

describe('composer prefill', () => {
  it('fills the draft, clears the text error, and asks for focus', async () => {
    const { controller, draft } = await ready()
    draft.value = '   '
    controller.send()

    controller.prefill('Summarize the latest Juya AI 早报 for a beginner')

    expect(draft.value).toBe('Summarize the latest Juya AI 早报 for a beginner')
    expect(controller.vm.value.errors.text).toBeUndefined()
    expect(controller.focusToken.value).toBe(1)
  })

  it('sets ask-about target and clears the draft', async () => {
    const { controller, draft } = await ready()
    draft.value = 'scratch'

    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    controller.askAbout(ref)

    expect(draft.value).toBe('')
    expect(controller.targetRef.value).toEqual(ref)
    expect(controller.vm.value.ref).toEqual(ref)
    expect(controller.vm.value.placeholder).toBe('Ask about d15 #3…')
    expect(controller.focusToken.value).toBe(1)
  })

  it('stages a research entry without sending or discarding the draft', async () => {
    const { controller, draft, sends } = await ready()
    draft.value = 'scratch'
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }

    controller.research(ref)

    expect(draft.value).toBe('scratch')
    expect(sends).toEqual([])
    expect(controller.vm.value.ref).toEqual(ref)
    expect(controller.vm.value.scope).toBe('research')
    expect(controller.vm.value.placeholder).toBe('Ask one question about d15 #3…')
    expect(controller.focusToken.value).toBe(1)

    controller.askAbout(ref)
    expect(controller.vm.value.scope).toBe('ask')
    expect(draft.value).toBe('')
  })

  it('sends a research question for the staged entry and clears it', async () => {
    const { controller, draft, sends, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    controller.research(ref)
    draft.value = '  Can it run on 8 GB?  '

    expect(controller.send()).toBe(true)

    expect(sends[0]?.body).toMatchObject({
      content: 'Can it run on 8 GB?',
      research_target: { digest_id: 15, display_rank: 3 },
    })
    expect(sends[0]?.body.followup_action).toBeUndefined()
    expect(sends[0]?.body.followup_target).toBeUndefined()
    expect(sends[0]?.body.research_continuation_of).toBeUndefined()
    expect(sends[0]?.body.client_request_id).toBeTruthy()
    expect(marked[0]?.ref).toEqual(ref)
    expect(draft.value).toBe('')
    expect(controller.vm.value.ref).toBeNull()
    expect(controller.vm.value.scope).toBe('none')
  })

  it('sends a research question with no source selected, since research reads none', async () => {
    const { controller, draft, sends, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    await controller.toggleSource('juya')
    expect(controller.selected.value).toEqual([])
    controller.research(ref)
    draft.value = 'Can it run on 8 GB?'

    expect(controller.send()).toBe(true)
    expect(sends[0]?.body.research_target).toEqual({ digest_id: 15, display_rank: 3 })
    expect(marked[0]?.ref).toEqual(ref)
  })

  it('asks for a question, not a topic, when a research scope is blank', async () => {
    const { controller, draft, sends } = await ready()
    controller.research({ digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })
    draft.value = '   '

    expect(controller.send()).toBe(false)
    expect(controller.vm.value.errors).toEqual({ text: 'Type a question first.' })
    expect(sends).toEqual([])
  })

  it('asks about a saved record without fetching, keeping its entry for the chip', async () => {
    const { controller, draft, sends } = await ready()
    draft.value = 'scratch'
    const entry: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }

    controller.askRecord('req-"research\\note', entry)

    expect(draft.value).toBe('scratch')
    expect(sends).toEqual([])
    expect(controller.vm.value.scope).toBe('record')
    expect(controller.vm.value.ref).toEqual(entry)
    expect(controller.vm.value.recordId).toBe('req-"research\\note')
    expect(controller.vm.value.placeholder).toBe('Ask about this saved research…')
    expect(controller.focusToken.value).toBe(1)

    draft.value = '  Which format?  '
    expect(controller.send()).toBe(true)

    expect(sends[0]?.body.content).toBe(
      `Research record ${JSON.stringify('req-"research\\note')}: Which format?`,
    )
    expect(sends[0]?.body.research_target).toBeUndefined()
    expect(sends[0]?.body.research_continuation_of).toBeUndefined()
    expect(sends[0]?.body.followup_action).toBeUndefined()
    expect(sends[0]?.body.followup_target).toBeUndefined()
    expect(controller.vm.value.scope).toBe('none')
  })

  it('drops a staged entry when the question moves to a saved record', async () => {
    const { controller, sends } = await ready()
    controller.research({ digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })

    controller.askRecord('req-research', { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })
    controller.setText('Which format?')
    controller.send()

    expect(sends[0]?.body.research_target).toBeUndefined()
    expect(sends[0]?.body.content).toBe('Research record "req-research": Which format?')
  })

  it('reads more sources for a saved record immediately without touching the draft', async () => {
    const harness = makeComposer()
    const controller = createComposerController({
      ...harness.deps,
      lifecycle: {
        ...harness.deps.lifecycle,
        async send(sessionId: string, body: PostMessageBody): Promise<void> {
          harness.sends.push({ sessionId, body })
          harness.snapshot.value = { ...idleSnapshot(), state: 'streaming' }
        },
      } as RequestLifecycle,
    })
    await controller.load()
    const { draft, sends } = harness
    controller.research({ digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })
    draft.value = 'scratch'

    expect(controller.readMore('req-research')).toBe(true)
    expect(controller.readMore('req-research')).toBe(false)

    expect(sends).toHaveLength(1)
    expect(sends[0]?.body.content).toBe('Refresh')
    expect(sends[0]?.body.research_continuation_of).toBe('req-research')
    expect(sends[0]?.body.client_request_id).toBeTruthy()
    expect(sends[0]?.body.research_target).toBeUndefined()
    expect(sends[0]?.body.followup_action).toBeUndefined()
    expect(draft.value).toBe('scratch')
    expect(controller.vm.value.scope).toBe('research')
    expect(controller.vm.value.ref?.digestId).toBe(15)
  })

  it('marks a research send with its research identity', async () => {
    const { controller, draft, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    controller.research(ref)
    draft.value = 'Can it run on 8 GB?'

    controller.send()

    expect(marked.at(-1)?.research).toEqual({
      kind: 'research',
      ref,
      question: 'Can it run on 8 GB?',
      retrieves: true,
      recordRequestId: null,
      continuationOf: null,
    })
  })

  it('marks a read-more continuation with its label, entry and the record it continues', async () => {
    const { controller, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }

    expect(controller.readMore('req-research', ref)).toBe(true)

    expect(marked.at(-1)).toMatchObject({
      text: 'Read more sources',
      research: {
        kind: 'read_more',
        ref,
        retrieves: true,
        continuationOf: 'req-research',
      },
    })
  })

  it('restores a cancelled research request as its question and chip, without sending', async () => {
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const { controller, draft, sends } = await ready({
      recovery: () => ({
        kind: 'research',
        ref,
        question: 'Can it run on 8 GB?',
        retrieves: true,
        recordRequestId: null,
        continuationOf: null,
      }),
    })
    draft.value = 'scratch'

    controller.runAgain()

    expect(draft.value).toBe('Can it run on 8 GB?')
    expect(controller.vm.value.scope).toBe('research')
    expect(controller.vm.value.ref).toEqual(ref)
    expect(sends).toEqual([])
  })

  it('restores a saved question with its saved scope', async () => {
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const { controller, draft, sends } = await ready({
      recovery: () => ({
        kind: 'saved_question',
        ref,
        question: 'Why?',
        retrieves: false,
        recordRequestId: 'req-research',
        continuationOf: null,
      }),
    })

    controller.runAgain()

    expect(draft.value).toBe('Why?')
    expect(controller.vm.value.scope).toBe('record')
    expect(sends).toEqual([])
  })

  it('resends the research an unavailable reply reported, leaving the draft and scope alone', async () => {
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const { controller, draft, sends } = await ready({
      recovery: () => ({
        kind: 'research',
        ref,
        question: 'Can it run on 8 GB?',
        retrieves: true,
        recordRequestId: null,
        continuationOf: null,
      }),
    })
    draft.value = 'scratch'

    expect(controller.retryResearch(9)).toBe(true)

    expect(sends).toHaveLength(1)
    expect(sends[0]?.body).toMatchObject({
      content: 'Can it run on 8 GB?',
      research_target: { digest_id: 15, display_rank: 3 },
    })
    expect(sends[0]?.body.research_continuation_of).toBeUndefined()
    expect(draft.value).toBe('scratch')
    expect(controller.vm.value.scope).toBe('none')
  })

  it('repeats a failed read-more once and leaves the draft alone', async () => {
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const { controller, draft, sends } = await ready({
      recovery: () => ({
        kind: 'read_more',
        ref,
        question: 'Read more sources',
        retrieves: true,
        recordRequestId: null,
        continuationOf: 'req-research',
      }),
    })
    draft.value = 'scratch'

    controller.runAgain()

    expect(sends).toHaveLength(1)
    expect(sends[0]?.body.research_continuation_of).toBe('req-research')
    expect(sends[0]?.body.content).toBe('Refresh')
    expect(draft.value).toBe('scratch')
  })

  it('re-answers from saved evidence with Continue, which fetches nothing', async () => {
    const harness = makeComposer()
    const controller = createComposerController({
      ...harness.deps,
      lifecycle: {
        ...harness.deps.lifecycle,
        async send(sessionId: string, body: PostMessageBody): Promise<void> {
          harness.sends.push({ sessionId, body })
          harness.snapshot.value = { ...idleSnapshot(), state: 'streaming' }
        },
      } as RequestLifecycle,
    })
    await controller.load()
    controller.research({ digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' })
    harness.draft.value = 'scratch'

    expect(controller.reanswer('req-research')).toBe(true)
    expect(controller.reanswer('req-research')).toBe(false)

    expect(harness.sends).toHaveLength(1)
    expect(harness.sends[0]?.body.content).toBe('Continue')
    expect(harness.sends[0]?.body.research_continuation_of).toBe('req-research')
    expect(harness.draft.value).toBe('scratch')
    expect(controller.vm.value.scope).toBe('research')
  })

  it('sends the deep-dive bubble in the entry language', async () => {
    const { controller, sends, marked } = await ready()
    const ref: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell', lang: 'zh-CN' }

    expect(controller.deepDive(ref)).toBe(true)
    expect(sends[0]?.body.content).toBe('深入了解：NVIDIA/OpenShell')
    expect(sends[0]?.body.followup_action).toBe('deep_dive')
    expect(marked[0]?.text).toBe('深入了解：NVIDIA/OpenShell')

    const english: RefVm = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    controller.deepDive(english)
    expect(sends[1]?.body.content).toBe('Deep dive: NVIDIA/OpenShell')
  })

  it('refills from the last user message on Run again and focuses', async () => {
    const harness = makeComposer()
    const controller = createComposerController({
      ...harness.deps,
      runAgain: () => {
        harness.draft.value = 'What shipped this week?'
      },
    })
    await controller.load()

    controller.runAgain()

    expect(harness.draft.value).toBe('What shipped this week?')
    expect(controller.focusToken.value).toBe(1)
  })
})

describe('composer count notice', () => {
  it('hides the notice the moment it is dismissed and remembers it', async () => {
    let seen = false
    const { controller } = await ready({
      countsSeen: () => seen,
      writeCountsSeen: () => {
        seen = true
      },
    })

    expect(controller.vm.value.countsSeen).toBe(false)
    controller.dismissCounts()

    expect(controller.vm.value.countsSeen).toBe(true)
    expect(seen).toBe(true)
  })

  it('hands the caret back to the composer after dismissing', async () => {
    const { controller } = await ready()

    controller.dismissCounts()

    expect(controller.focusToken.value).toBe(1)
  })
})
