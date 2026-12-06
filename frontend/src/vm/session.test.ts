import { describe, expect, it } from 'vitest'

import type { DigestEntryView, MessageOut, SessionOut } from '@/api/generated/types.gen'
import {
  groupSessions,
  summarizeRequest,
  toMessageVm,
  toMessages,
  toRequestStateVm,
  toSessionVm,
} from '@/vm'
import { toResearchViewVm } from '@/vm/research'

const CANCELLED_TEXT = 'The request was cancelled.'

function message(overrides: Partial<MessageOut> = {}): MessageOut {
  return {
    id: 1,
    session_id: 's1',
    sequence: 1,
    role: 'user',
    content: 'What shipped this week?',
    run_id: null,
    created_at: '2026-10-01T20:04:00Z',
    digest_id: null,
    warnings: [],
    digest: null,
    ...overrides,
  }
}

describe('toMessageVm kinds', () => {
  it('carries a pending Juya confirmation on the user message', () => {
    const vm = toMessageVm(
      message({
        juya_confirmation: {
          story_count: 24,
          issue: '2026-10',
          issue_number: '42',
        },
      }),
    )

    expect(vm.juyaConfirm).toEqual({
      storyCount: 24,
      issue: '2026-10',
      issueNumber: '42',
    })
  })

  it('marks a user message', () => {
    const vm = toMessageVm(message())

    expect(vm.kind).toBe('user')
    expect(vm.text).toBe('What shipped this week?')
    expect(vm.createdAt).toBe('2026-10-01T20:04:00Z')
    expect(vm.digest).toBeUndefined()
  })

  it('marks an assistant message with a digest as a digest reply', () => {
    const vm = toMessageVm(
      message({
        id: 2,
        sequence: 2,
        role: 'assistant',
        content: 'Digest',
        run_id: 4,
        digest_id: 15,
        digest: {
          generated_at: '2026-10-01T20:04:00Z',
          entries: [],
        },
      }),
    )

    expect(vm.kind).toBe('digest')
    expect(vm.digest?.ref).toBe('d15')
    expect(vm.digest?.itemCount).toBe(0)
  })

  it('keeps a saved research summary on the settled reply', () => {
    const saved = toMessageVm(
      message({
        id: 4,
        sequence: 4,
        role: 'assistant',
        content: 'Saved research answer.',
        research: {
          record_request_id: 'req-research',
          stop_reason: 'retrieval_limit',
          continuation_available: true,
        },
      }),
    )

    expect(saved.kind).toBe('markdown')
    expect(saved.research).toEqual({
      recordRequestId: 'req-research',
      stopReason: 'retrieval_limit',
      continuationAvailable: true,
    })

    const plain = toMessageVm(
      message({ id: 5, sequence: 5, role: 'assistant', content: 'Ordinary answer.' }),
    )
    expect(plain.research).toBeUndefined()
  })

  it('gives a research reply the entry it asked about, with its language', () => {
    const reply = toMessageVm(
      message({
        id: 4,
        sequence: 4,
        role: 'assistant',
        content: 'Saved research answer.',
        research: {
          record_request_id: 'req-research',
          stop_reason: 'retrieval_limit',
          continuation_available: true,
        },
        research_request: {
          kind: 'research',
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          retrieves: true,
          language: 'zh-CN',
          continues_message_id: null,
          record_request_id: 'req-research',
        },
      }),
    )

    expect(reply.research?.ref).toEqual({ digestId: 15, rank: 3, title: '#3', lang: 'zh-CN' })
  })

  it('keeps what a research request asked on its user row and reply', () => {
    const request = {
      kind: 'research' as const,
      target: { digest_id: 15, display_rank: 3 },
      question: 'Can it run?',
      retrieves: true,
      language: 'en',
      continues_message_id: null,
      record_request_id: 'req-research',
    }
    const user = toMessageVm(
      message({ id: 3, sequence: 3, role: 'user', content: 'Can it run?', research_request: request }),
    )
    const reply = toMessageVm(
      message({ id: 4, sequence: 4, role: 'assistant', content: 'Answer.', research_request: request }),
    )

    const expected = {
      kind: 'research',
      ref: { digestId: 15, rank: 3, title: '#3', lang: 'en' },
      question: 'Can it run?',
      retrieves: true,
      recordRequestId: 'req-research',
      continuationOf: null,
    }
    expect(user.researchRequest).toEqual(expected)
    expect(reply.researchRequest).toEqual(expected)
  })

  it('maps a research reply to its structured view, in its entry language', () => {
    const view = {
      kind: 'research' as const,
      record_request_id: 'req-2',
      stop_reason: 'retrieval_limit',
      continuation_available: true,
      summary: 'Yes.',
      documented: [],
      estimates: [],
      qualifications: [],
      unresolved_gap: null,
      limitations: [],
      sources: [],
      evidence_at: null,
    }
    const reply = toMessageVm(
      message({
        id: 4,
        sequence: 4,
        role: 'assistant',
        content: 'Answer.',
        research_request: {
          kind: 'read_more',
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          retrieves: true,
          language: 'zh-CN',
          continues_message_id: 9,
          record_request_id: 'req-2',
        },
        research_view: view,
      }),
    )

    expect(reply.researchView).toEqual(
      toResearchViewVm(view, {
        lang: 'zh-CN',
        ref: { digestId: 15, rank: 3, title: '#3', lang: 'zh-CN' },
        retrieves: true,
        requestKind: 'read_more',
        continuesMessageId: 9,
      }),
    )
    expect(reply.researchView?.continuesMessageId).toBe(9)
    expect(reply.researchView?.saved).toBe(false)

    const savedQuestion = toMessageVm(
      message({
        id: 6,
        sequence: 6,
        role: 'assistant',
        content: 'Answer.',
        research_request: {
          kind: 'saved_question',
          target: { digest_id: 15, display_rank: 3 },
          question: 'Why?',
          retrieves: false,
          continues_message_id: null,
          record_request_id: 'req-2',
        },
        research_view: { ...view, kind: 'saved', continuation_available: false },
      }),
    )
    expect(savedQuestion.researchView?.saved).toBe(true)
    expect(savedQuestion.researchView?.ask).toBe(true)
    expect(savedQuestion.researchView?.lang).toBe('en')

    const plain = toMessageVm(
      message({ id: 5, sequence: 5, role: 'assistant', content: 'Ordinary answer.' }),
    )
    expect(plain.researchView).toBeUndefined()
  })

  it('shows a research user row as what it asked, not its wire text', () => {
    const request = (overrides: Partial<NonNullable<MessageOut['research_request']>>) => ({
      kind: 'research' as const,
      target: { digest_id: 15, display_rank: 3 },
      question: 'Can it run?',
      retrieves: true,
      language: 'en',
      continues_message_id: null,
      record_request_id: 'req-research',
      ...overrides,
    })
    const saved = toMessageVm(
      message({
        id: 3,
        sequence: 3,
        role: 'user',
        content: 'Research record "req-research": Why?',
        research_request: request({ kind: 'saved_question', question: 'Why?' }),
      }),
    )
    const more = toMessageVm(
      message({
        id: 4,
        sequence: 4,
        role: 'user',
        content: 'Refresh',
        research_request: request({ kind: 'read_more', language: 'zh-CN' }),
      }),
    )
    const reanswer = toMessageVm(
      message({
        id: 5,
        sequence: 5,
        role: 'user',
        content: 'Continue',
        research_request: request({ kind: 'reanswer' }),
      }),
    )
    const typed = toMessageVm(
      message({
        id: 6,
        sequence: 6,
        role: 'user',
        content: 'Research it',
        research_request: request({}),
      }),
    )

    expect(saved.text).toBe('Why?')
    expect(saved.ref?.title).toBe('#3')
    expect(more.text).toBe('读取更多来源')
    expect(reanswer.text).toBe('Re-answer from saved evidence')
    expect(typed.text).toBe('Research it')
  })

  it('keeps the re: link on a research reply whose question is on an older page', () => {
    const reply = toMessageVm(
      message({
        id: 8,
        sequence: 8,
        role: 'assistant',
        content: 'Answer.',
        research_request: {
          kind: 'research',
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          retrieves: true,
          language: 'zh-CN',
          continues_message_id: null,
          record_request_id: 'req-research',
        },
      }),
      { digestTitles: new Map(), previousUserRef: null },
    )

    expect(reply.replyRef).toEqual({ digestId: 15, rank: 3, title: '#3', lang: 'zh-CN' })
  })

  it('reports why a research reply did not start', () => {
    const unavailable = toMessageVm(
      message({
        id: 5,
        sequence: 5,
        role: 'assistant',
        content: 'Research is not available yet.',
        research_unavailable: 'tokenizer',
      }),
    )

    expect(unavailable.unavailable).toBe('tokenizer')
    expect(toMessageVm(message({ id: 6, sequence: 6, role: 'assistant', content: 'Hi.' })).unavailable).toBeUndefined()
  })

  it('carries a pending research question and its choices', () => {
    const vm = toMessageVm(
      message({
        id: 9,
        sequence: 9,
        role: 'assistant',
        content: 'Which story should I research? Alpha; Beta',
        research_clarification: {
          kind: 'story',
          choices: ['Alpha', 'Beta'],
          active: true,
          language: 'zh-CN',
        },
      }),
    )

    expect(vm.clarification).toEqual({
      kind: 'story',
      choices: ['Alpha', 'Beta'],
      active: true,
      lang: 'zh-CN',
    })
  })

  it('leaves an entry clarification and a user row without choices', () => {
    const entry = toMessageVm(
      message({
        id: 10,
        sequence: 10,
        role: 'assistant',
        content: 'Which saved entry should I research?',
        research_clarification: {
          kind: 'entry',
          choices: [],
          active: true,
          language: null,
        },
      }),
    )
    const user = toMessageVm(
      message({
        research_clarification: {
          kind: 'story',
          choices: ['Alpha'],
          active: true,
          language: null,
        },
      }),
    )

    expect(entry.clarification).toBeUndefined()
    expect(user.clarification).toBeUndefined()
  })

  it('carries an Ask reply’s research offer with its entry', () => {
    const vm = toMessageVm(
      message({
        id: 11,
        sequence: 11,
        role: 'assistant',
        content: 'Not enough evidence.',
        research_offer: {
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          active: true,
          language: 'zh-CN',
        },
      }),
      { digestTitles: new Map([['15:3', 'NVIDIA/OpenShell']]), previousUserRef: null },
    )

    expect(vm.offer).toEqual({
      ref: { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell', lang: 'zh-CN' },
      question: 'Can it run?',
      active: true,
      lang: 'zh-CN',
    })
  })

  it('leaves a failed reply without an offer', () => {
    const vm = toMessageVm(
      message({
        id: 12,
        sequence: 12,
        role: 'assistant',
        content: 'Request failed.',
        research_offer: {
          target: { digest_id: 15, display_rank: 3 },
          question: 'Can it run?',
          active: true,
          language: null,
        },
      }),
    )

    expect(vm.offer).toBeUndefined()
  })

  it('marks a plain assistant reply as markdown', () => {
    const vm = toMessageVm(
      message({ id: 3, sequence: 3, role: 'assistant', content: '## Answer', run_id: null }),
    )

    expect(vm.kind).toBe('markdown')
    expect(vm.digest).toBeUndefined()
  })

  it('marks the cancelled reply', () => {
    const vm = toMessageVm(
      message({
        id: 4,
        sequence: 4,
        role: 'assistant',
        content: CANCELLED_TEXT,
        run_id: 5,
      }),
    )

    expect(vm.kind).toBe('cancelled')
    expect(vm.text).toBe(CANCELLED_TEXT)
  })

  it('marks the failure rows the backend persists for a failed run', () => {
    for (const content of ['Digest generation failed.', 'Request failed.']) {
      const vm = toMessageVm(
        message({ id: 6, sequence: 6, role: 'assistant', content, run_id: 5 }),
      )

      expect(vm.kind).toBe('failed')
      expect(vm.alert).toEqual({ kind: 'failed', message: content, canRunAgain: true })
    }
  })

  it('leaves a reply that only mentions a failure as markdown', () => {
    const vm = toMessageVm(
      message({
        id: 7,
        sequence: 7,
        role: 'assistant',
        content: 'Digest generation failed. Here is what to try next.',
        run_id: 5,
      }),
    )

    expect(vm.kind).toBe('markdown')
    expect(vm.alert).toBeUndefined()
  })

  it('carries the persisted connector warnings on a digest reply', () => {
    const vm = toMessageVm(
      message({
        id: 5,
        sequence: 5,
        role: 'assistant',
        digest_id: 15,
        digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
        warnings: [{ connector: 'zhihu', code: 'no_items', message: 'No items.' }],
      }),
    )

    expect(vm.digest?.warnings).toEqual([
      { source: 'zhihu', label: 'Zhihu', code: 'no_items', message: 'No items.' },
    ])
  })
})

describe('toMessages digest tally', () => {
  function digestEntry(kind: 'juya' | 'huggingface', rank: number): DigestEntryView {
    return {
      source_kind: kind as DigestEntryView['source_kind'],
      source_id: `${kind}-${rank}`,
      title: `${kind} item ${rank}`,
      source_name: kind,
      source_url: `https://example.com/${rank}`,
      summary: 's',
      why_it_matters: 'w',
      background_knowledge: 'b',
      display_rank: rank,
      follow_up_action: 'read' as const,
    }
  }

  it('counts the sources the question asked for, and names the empty one', () => {
    const vms = toMessages([
      message({
        id: 1,
        sequence: 1,
        request: {
          sources: ['juya', 'huggingface', 'openrouter'],
          per_source: null,
          counts: {},
          timeframe: null,
          windows: {},
          topics: [],
          language: null,
          audience: null,
        },
      }),
      message({
        id: 2,
        sequence: 2,
        role: 'assistant',
        run_id: 1,
        digest_id: 15,
        digest: {
          generated_at: '2026-10-01T20:04:00Z',
          entries: [digestEntry('juya', 1), digestEntry('huggingface', 2)],
        },
      }),
    ])

    const digest = vms[1]!.digest
    expect(digest?.sourcesTotal).toBe(3)
    expect(digest?.sourcesReturned).toBe(2)
    expect(digest?.warnings.map((warning) => warning.source)).toEqual(['openrouter'])
  })
})

describe('toRequestStateVm', () => {
  it('surfaces a failed request with its safe message and Run again', () => {
    const vm = toRequestStateVm({
      status: 'failed',
      error_code: 'workflow_error',
      error_message: 'Something went wrong.',
    })

    expect(vm).toEqual({
      kind: 'failed',
      message: 'Something went wrong.',
      canRunAgain: true,
    })
  })

  it('surfaces an interrupted request with the restart copy', () => {
    const vm = toRequestStateVm({ status: 'interrupted', error_code: null, error_message: null })

    expect(vm).toEqual({
      kind: 'interrupted',
      message: 'This request was interrupted by a restart',
      canRunAgain: true,
    })
  })

  it('offers to keep polling while the outcome is still unknown', () => {
    const vm = toRequestStateVm({
      status: 'failed',
      error_code: null,
      error_message: null,
      canRetryPoll: true,
    })

    expect(vm).toEqual({
      kind: 'failed',
      message: 'The request failed.',
      canRunAgain: true,
      canRetryPoll: true,
    })
  })

  it('leaves the polling offer out of every other alert', () => {
    expect(
      toRequestStateVm({ status: 'interrupted', canRetryPoll: true }),
    ).toEqual({
      kind: 'interrupted',
      message: 'This request was interrupted by a restart',
      canRunAgain: true,
    })
    expect(toRequestStateVm({ status: 'failed', canRetryPoll: false })).toEqual({
      kind: 'failed',
      message: 'The request failed.',
      canRunAgain: true,
    })
  })

  it('has no state for a request that is not failed or interrupted', () => {
    expect(toRequestStateVm({ status: 'succeeded', error_code: null, error_message: null })).toBeNull()
    expect(toRequestStateVm({ status: 'active', error_code: null, error_message: null })).toBeNull()
    expect(toRequestStateVm({ status: 'cancelled', error_code: null, error_message: null })).toBeNull()
  })
})

const NOW = new Date('2026-10-01T21:00:00')

function session(overrides: Partial<SessionOut> = {}): SessionOut {
  return {
    id: 's1',
    title: 'Open models & agent tools',
    connector_names: null,
    items_per_source: null,
    created_at: '2026-10-01T20:00:00',
    updated_at: '2026-10-01T20:09:00',
    digest_count: 2,
    active_request_id: null,
    ...overrides,
  }
}

describe('toSessionVm', () => {
  it('maps the sidebar fields', () => {
    const vm = toSessionVm(session(), NOW)

    expect(vm).toMatchObject({
      id: 's1',
      title: 'Open models & agent tools',
      isUntitled: false,
      digestCount: 2,
      busy: false,
      timeLabel: '20:09',
      groupLabel: 'Today',
    })
  })

  it('names an untitled session and flags it as empty', () => {
    const vm = toSessionVm(session({ title: null }), NOW)

    expect(vm.title).toBe('New conversation')
    expect(vm.isUntitled).toBe(true)
  })

  it('treats a blank title as untitled', () => {
    const vm = toSessionVm(session({ title: '   ' }), NOW)

    expect(vm.title).toBe('New conversation')
    expect(vm.isUntitled).toBe(true)
  })

  it('is busy while a request is active', () => {
    expect(toSessionVm(session({ active_request_id: 'r1' }), NOW).busy).toBe(true)
    expect(toSessionVm(session({ active_request_id: null }), NOW).busy).toBe(false)
  })

  it('defaults a missing digest count to zero', () => {
    expect(toSessionVm(session({ digest_count: undefined }), NOW).digestCount).toBe(0)
  })

  it('labels an older session with its month and a day stamp', () => {
    const vm = toSessionVm(
      session({ updated_at: '2026-09-21T09:40:00', digest_count: 1 }),
      NOW,
    )

    expect(vm.groupLabel).toBe('September')
    expect(vm.timeLabel).toBe('Sep 21')
  })

  it('includes the year for a session from another year', () => {
    const vm = toSessionVm(session({ updated_at: '2025-12-31T10:00:00' }), NOW)

    expect(vm.groupLabel).toBe('December 2025')
  })
})

describe('groupSessions', () => {
  it('groups by recency with Today first and preserves the given order', () => {
    const groups = groupSessions(
      [
        session({ id: 's1', updated_at: '2026-10-01T20:09:00' }),
        session({ id: 's2', updated_at: '2026-10-01T20:12:00' }),
        session({ id: 's3', updated_at: '2026-09-21T09:40:00' }),
        session({ id: 's4', updated_at: '2026-09-20T10:15:00' }),
      ],
      NOW,
    )

    expect(groups.map((group) => group.label)).toEqual(['Today', 'September'])
    expect(groups[0]?.sessions.map((vm) => vm.id)).toEqual(['s1', 's2'])
    expect(groups[1]?.sessions.map((vm) => vm.id)).toEqual(['s3', 's4'])
  })

  it('returns no groups for no sessions', () => {
    expect(groupSessions([], NOW)).toEqual([])
  })
})

describe('resolved request chips', () => {
  it('restores the sources and count a saved digest request actually used', () => {
    const vm = toMessageVm(
      message({
        request: {
          sources: ['github', 'juya'],
          per_source: 5,
          timeframe: 'this_week',
          topics: ['agents'],
          language: null,
          audience: null,
        },
      }),
    )

    expect(vm.chips?.sources.map((s) => s.kind)).toEqual(['github', 'juya'])
    expect(vm.chips?.perSource).toBe(5)
  })

  it('shows no count chip when the request had no per-source limit', () => {
    const vm = toMessageVm(
      message({
        request: {
          sources: ['juya'],
          per_source: null,
          timeframe: 'latest',
          topics: [],
          language: 'zh-CN',
          audience: 'beginner',
        },
      }),
    )

    expect(vm.chips?.sources.map((s) => s.kind)).toEqual(['juya'])
    expect(vm.chips?.perSource).toBeNull()
  })

  it('leaves a clarification or general answer without chips', () => {
    const vm = toMessageVm(message({ request: null }))

    expect(vm.chips).toBeUndefined()
  })
})

describe('deep-dive related ranks', () => {
  const DIGEST_ENTRY = {
    source_kind: 'github',
    source_id: 'gh:qwen-agent',
    title: 'Qwen/Qwen-Agent',
    source_name: 'GitHub',
    source_url: 'https://github.com/Qwen/Qwen-Agent',
    summary: 'An agent framework.',
    why_it_matters: 'It is the same model family as the model listing.',
    display_rank: 3,
    follow_up_action: 'try',
    confidence_caveat: null,
    related_display_ranks: [5],
  }

  function transcript(action: 'deep_dive' | 'ask' = 'deep_dive', related = [5]) {
    return toMessages([
      message({
        id: 1,
        sequence: 1,
        role: 'assistant',
        content: '',
        digest_id: 15,
        digest: {
          generated_at: '2026-10-01T20:04:00Z',
          entries: [{ ...DIGEST_ENTRY, related_display_ranks: related }],
        },
      } as Partial<MessageOut>),
      message({
        id: 2,
        sequence: 2,
        content: 'Deep dive on Qwen-Agent',
        followup_action: action,
        followup_target: { digest_id: 15, display_rank: 3 },
      }),
      message({
        id: 3,
        sequence: 3,
        role: 'assistant',
        content: 'It wraps tool calls.',
      }),
    ])
  }

  it('carries the target entry ranks on the deep-dive reply', () => {
    const [, , reply] = transcript()

    expect(reply?.relatedRanks).toEqual([5])
  })

  it('carries no ranks on an ask reply', () => {
    const [, , reply] = transcript('ask')

    expect(reply?.relatedRanks).toBeUndefined()
  })

  it('carries no ranks when the target entry has none', () => {
    const [, , reply] = transcript('deep_dive', [])

    expect(reply?.relatedRanks).toBeUndefined()
  })

  it('uses the ranks the message carries when the target digest is off-page', () => {
    const [, reply] = toMessages([
      message({
        id: 2,
        sequence: 2,
        content: 'Deep dive on something older',
        followup_action: 'deep_dive',
        followup_target: { digest_id: 99, display_rank: 3 },
      }),
      message({
        id: 3,
        sequence: 3,
        role: 'assistant',
        content: 'It wraps tool calls.',
        followup_related_display_ranks: [2],
      }),
    ])

    expect(reply?.relatedRanks).toEqual([2])
  })

  it('carries no ranks when the target digest is not in the transcript', () => {
    const [, , reply] = toMessages([
      message({
        id: 2,
        sequence: 2,
        content: 'Deep dive on something older',
        followup_action: 'deep_dive',
        followup_target: { digest_id: 99, display_rank: 3 },
      }),
      message({ id: 3, sequence: 3, role: 'assistant', content: 'It wraps tool calls.' }),
    ])

    expect(reply?.relatedRanks).toBeUndefined()
  })
})

describe('collection outcomes', () => {
  it('maps a finished empty collect to no eligible results', () => {
    const [user, assistant] = toMessages([
      message({
        id: 1,
        sequence: 1,
        role: 'user',
        content: 'What shipped in speech models?',
        request: {
          sources: ['github'],
          per_source: 5,
          timeframe: 'past week',
          topics: ['speech models'],
          language: 'en',
          audience: null,
        },
      }),
      message({
        id: 2,
        sequence: 2,
        role: 'assistant',
        content: '',
        run_id: 4,
        digest_id: 15,
        digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
        collection_outcome: 'no_eligible',
      }),
    ])

    expect(user?.kind).toBe('user')
    expect(assistant?.kind).toBe('noresults')
    expect(assistant?.collection).toEqual({
      outcome: 'no_eligible',
      sources: ['github'],
      topic: 'speech models',
      timeframe: 'past week',
      failedSource: null,
      reason: null,
    })
  })

  it('maps a source failure to a collection failure, not no results', () => {
    const [, assistant] = toMessages([
      message({
        id: 1,
        sequence: 1,
        role: 'user',
        request: {
          sources: ['github', 'huggingface'],
          per_source: 5,
          timeframe: null,
          topics: [],
          language: null,
          audience: null,
        },
      }),
      message({
        id: 2,
        sequence: 2,
        role: 'assistant',
        content: '',
        run_id: 4,
        digest_id: 16,
        digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
        warnings: [
          {
            connector: 'github',
            code: 'search_failed',
            message: 'GitHub search returned 503.',
          },
        ],
        collection_outcome: 'failed',
      }),
    ])

    expect(assistant?.kind).toBe('collectfailed')
    expect(assistant?.collection).toMatchObject({
      outcome: 'failed',
      failedSource: 'github',
      reason: 'GitHub search returned 503.',
    })
  })

  it('attaches a repeat only when the previous user message stored a resolution', () => {
    const stored = {
      sources: ['github'],
      per_source: 5,
      timeframe: 'past week',
      topics: ['agents'],
      language: 'en',
      audience: null,
    }
    const digest = message({
      id: 8,
      sequence: 2,
      role: 'assistant',
      content: '',
      run_id: 4,
      digest_id: 15,
      digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
      collection_outcome: 'results',
    })
    const [, withRequest] = toMessages([
      message({
        id: 7,
        content: 'What shipped?',
        request: stored,
      }),
      digest,
    ])
    const [, withoutRequest] = toMessages([
      message({ id: 7, content: 'What shipped?' }),
      digest,
    ])

    expect(withRequest?.repeat).toMatchObject({
      userMessageId: 7,
      text: 'What shipped?',
      sources: ['github'],
      perSource: 5,
    })
    expect(withoutRequest?.repeat).toBeUndefined()
  })

  it('adds the effective window from a saved window_widened warning to the summary', () => {
    const stored = {
      sources: ['openrouter'],
      per_source: 5,
      timeframe: 'today',
      windows: { openrouter: 'today' },
      topics: [],
      language: null,
      audience: null,
    }
    const digestWith = (detail: string | null) =>
      message({
        id: 8,
        sequence: 2,
        role: 'assistant',
        content: '',
        run_id: 4,
        digest_id: 15,
        digest: { generated_at: '2026-10-01T20:04:00Z', entries: [] },
        collection_outcome: 'results',
        warnings: [
          { connector: 'openrouter', code: 'window_widened', message: 'widened', detail },
        ],
      })
    const user = message({ id: 7, content: 'Digest today', request: stored })
    const [, widened] = toMessages([
      user,
      digestWith('{"requested_timeframe":"today","effective_timeframe":"last_7_days"}'),
    ])
    const [, malformed] = toMessages([user, digestWith('not json')])

    expect(widened?.repeat?.summary).toBe('OpenRouter · 5 per source · today → last 7 days')
    expect(malformed?.repeat?.summary).toBe('OpenRouter · 5 per source · today')
  })

  it('summarizes a stored request the way the prototype does', () => {
    expect(
      summarizeRequest({
        sources: ['juya', 'github'],
        per_source: 5,
        timeframe: 'past week',
        topics: ['agents'],
        language: 'en',
        audience: null,
      }),
    ).toBe('Juya, GitHub · 5 per source · past week · English')
    expect(
      summarizeRequest({
        sources: ['juya'],
        per_source: null,
        counts: {},
        timeframe: 'latest',
        topics: [],
        language: null,
        audience: null,
      }),
    ).not.toContain('all stories')
    expect(
      summarizeRequest({
        sources: ['github'],
        per_source: null,
        counts: { github: '3 of 5' },
        timeframe: null,
        topics: [],
        language: null,
        audience: null,
      }),
    ).toContain('GitHub · 3 of 5')
    expect(
      summarizeRequest({
        sources: ['juya'],
        per_source: null,
        counts: { juya: 'all' },
        timeframe: null,
        topics: [],
        language: null,
        audience: null,
      }),
    ).toBe('Juya · all stories')
  })
})

describe('summarizeRequest language', () => {
  it('writes the request summary in Chinese', () => {
    expect(
      summarizeRequest(
        {
          sources: ['juya', 'github'],
          per_source: 2,
          timeframe: 'this_week',
          topics: [],
          language: 'zh-CN',
          audience: null,
        },
        'zh-CN',
      ),
    ).toBe('Juya、GitHub · 每个来源 2 条 · 本周 · 中文')
    expect(
      summarizeRequest(
        {
          sources: ['juya', 'github', 'huggingface'],
          per_source: null,
          counts: { juya: '2 of 5', github: '3 of 5', huggingface: 'all' },
          timeframe: 'today',
          topics: [],
          language: null,
          audience: null,
        },
        'zh-CN',
      ),
    ).toBe('Juya、GitHub、Hugging Face · 2/5, 3/5, 全部 · 今天')
  })

  it('names known timeframes in English instead of their raw token', () => {
    expect(
      summarizeRequest({
        sources: ['github'],
        per_source: 5,
        timeframe: 'this_week',
        topics: [],
        language: null,
        audience: null,
      }),
    ).toBe('GitHub · 5 per source · this week')
  })
})

describe('summarizeRequest per-source windows', () => {
  it('names each source window when they differ', () => {
    expect(
      summarizeRequest({
        sources: ['juya', 'openrouter'],
        per_source: 5,
        counts: {},
        timeframe: null,
        windows: { juya: '', openrouter: 'last_7_days' },
        topics: [],
        language: 'en',
        audience: null,
      }),
    ).toBe('Juya, OpenRouter · 5 per source · OpenRouter: last 7 days · English')
  })

  it('prints one window without a source prefix when every source agrees', () => {
    expect(
      summarizeRequest({
        sources: ['openrouter'],
        per_source: 5,
        counts: {},
        timeframe: null,
        windows: { openrouter: 'last_7_days' },
        topics: [],
        language: null,
        audience: null,
      }),
    ).toBe('OpenRouter · 5 per source · last 7 days')
  })

  it('writes per-source windows in Chinese', () => {
    expect(
      summarizeRequest(
        {
          sources: ['juya', 'openrouter'],
          per_source: 5,
          counts: {},
          timeframe: null,
          windows: { juya: '', openrouter: 'last_7_days' },
          topics: [],
          language: 'en',
          audience: null,
        },
        'zh-CN',
      ),
    ).toBe('Juya、OpenRouter · 每个来源 5 条 · OpenRouter：近 7 天 · 英文')
  })

  it('keeps the shared timeframe as one label', () => {
    expect(
      summarizeRequest({
        sources: ['juya', 'openrouter'],
        per_source: 5,
        counts: {},
        timeframe: 'last_7_days',
        windows: { juya: 'last_7_days', openrouter: 'last_7_days' },
        topics: [],
        language: null,
        audience: null,
      }),
    ).toBe('Juya, OpenRouter · 5 per source · last 7 days')
  })

  it('shows requested and effective windows for a widened source', () => {
    const request = {
      sources: ['juya', 'openrouter'],
      per_source: 5,
      counts: {},
      timeframe: 'today',
      windows: { juya: 'today', openrouter: 'today' },
      topics: [],
      language: null,
      audience: null,
    }

    expect(summarizeRequest(request, 'en', { openrouter: 'last_7_days' })).toBe(
      'Juya, OpenRouter · 5 per source · Juya: today · OpenRouter: today → last 7 days',
    )
    expect(
      summarizeRequest({ ...request, sources: ['openrouter'] }, 'en', {
        openrouter: 'last_7_days',
      }),
    ).toBe('OpenRouter · 5 per source · today → last 7 days')
  })

  it('prints nothing extra when the request carries no windows', () => {
    expect(
      summarizeRequest({
        sources: ['juya', 'openrouter'],
        per_source: 5,
        counts: {},
        timeframe: null,
        windows: { juya: '', openrouter: '' },
        topics: [],
        language: null,
        audience: null,
      }),
    ).toBe('Juya, OpenRouter · 5 per source')
  })
})
