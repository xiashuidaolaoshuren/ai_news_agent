# Implementation plan: Research experience in the web app

**Spec:** `docs/superpowers/specs/2026-10-29-agent-loop-and-entry-research-design.md` (research behavior). The approved interface is the OpenDesign prototype `research-chat-prototype.html` (project `ai-news-research-agent-28e5`, sha256 `a5839b662736…`).
**Depends on:** `docs/superpowers/plans/2026-10-29-agent-loop-and-entry-research-plan.md` (R1–R9, shipped)
**Created:** 2026-12-02
**Goal scope:** One goal: the web app shows what research is doing, what the next message will do, and where each claim came from, both live and after a reload.

## Summary

The research backend stays as it is: same loop, budgets, scope policy, request fields, and record schema. The API gains additive message fields built from data already saved. The web app gains labelled composer scopes, a research running card, a structured answer with numbered citations, separate "Read more sources" and "Re-answer from saved evidence" actions, clarification and offer buttons, and recovery that keeps the research scope. One backend wording bug is fixed.

Out of scope: per-source progress during a run, new stop reasons or budgets, a schema migration, structured rendering in session search or history excerpts, the CLI and Discord surfaces, and source titles (records have none).

## Discovery notes

- Reuse: `research_records` already stores the answer, findings, passage ids, evidence, outcomes, limitations, gap, and stop reason. No migration.
- Reuse: `request.interpretation` already stores `research` (target, question, subject, continuation_of), `research_followup`, `research_offer`, and `pending`. `set_request_interpretation` merges keys.
- Reuse: `followup_projection` and `research_summaries_for_messages` are the pattern for message metadata.
- Reuse: `DraftScope` (`ask | research | record`), `RefChip`, `RunCard` styles, `CancelledReply` / `FailedReply`, `i18n/labels.ts`, and entry `output_language`.
- Constraint: `MessageOut.research` and `done.research` keep their three fields. New data goes in new optional fields.
- Constraint: `continuation_of` with `Continue` does not retrieve; `Refresh` retrieves. Both exist already.
- Constraint: records hold no citation on the summary, no page titles, and for unread sources only the URL, outcome, and completeness.
- Constraint: the thread reloads messages when a run settles, so the new fields are needed on `MessageOut` only.
- Constraint: stored message `content` is not rewritten. The structured view replaces its rendering, so old replies upgrade too and replay is unchanged.
- Anti-goals: no research loop changes, no new visual language, no drive-by refactor of `chat.py` or `Thread.vue` beyond moving research markup into its own components.

## Deviations from the prototype

| Prototype | Plan | Why |
|---|---|---|
| Offer reads "Saved evidence doesn't answer this. Research can read the original source." | "Research can read the original source for this question." | The backend offers research after every Ask reply and does not judge whether evidence answered |
| Three source relationship labels | Adds "Saved digest excerpt" | Seeded digest excerpts have no relationship, only a snapshot time |

## File map

| Path | Create/Modify | Responsibility | Public surface | Verified/Provisional |
|---|---|---|---|---|
| `src/ai_news_agent/services/research_view.py` | create | Turn a record into the public answer view | `build_research_view(record, *, kind)` | provisional |
| `src/ai_news_agent/services/research.py` | modify | Saved-evidence wording fix; saved reply returns its view; name the unavailable cases | `build_evidence_answer`, `ResearchTurn.unavailable` | verified |
| `src/ai_news_agent/services/chat.py` | modify | Persist saved reply view, continuation mode, unavailable case, offer without the trailing sentence | `ChatService.stream_events` | verified |
| `src/ai_news_agent/services/session_service.py` | modify | Project research metadata per message | `research_projection(session_id)` | verified |
| `src/ai_news_agent/repositories/digest_store.py` | modify | Load research records for a message page | `research_records_for_messages(session_id, message_ids)` | verified |
| `src/ai_news_agent/api/schemas/sessions.py`, `api/routers/sessions.py` | modify | Additive `MessageOut` fields | see R10, R11 | verified |
| `frontend/src/api/generated/` | regenerate | API types | `npm run gen:api` | verified |
| `frontend/src/stores/composer.ts`, `vm/composer.ts`, `vm/types.ts` | modify | Scopes, continuation actions, offer and choice sends | composer store | verified |
| `frontend/src/components/composer/Composer.vue`, `components/thread/RefChip.vue` | modify | Labelled removable chips, scope button and helper line | props | verified |
| `frontend/src/components/thread/EntryRow.vue`, `HfTable.vue`, `components/ui/AppIcon.vue` | modify | Distinct research icon | — | verified |
| `frontend/src/stores/thread.ts`, `vm/session.ts`, `vm/run.ts` | modify | Reload identity, run-again scope, research run state | `MessageVm`, `RunVm` | verified |
| `frontend/src/App.vue` | modify | Wire the research actions and saved-question entry ref from Thread to the composer | `composer.readMore`, `composer.reanswer`, `composer.askRecord(id, ref)` | verified |
| `frontend/src/vm/research.ts` | create | Pure mapping for views, stop lines, source rows, host and path | exports | provisional |
| `frontend/src/components/research/ResearchReply.vue`, `ResearchSources.vue`, `ResearchRunCard.vue`, `ResearchClarify.vue`, `ResearchOffer.vue` | create | One research surface each | props and emits | provisional split |
| `frontend/src/stores/composer.ts`, `App.vue`, `vm/session.ts`, `styles/research.css` | modify | Subject choice and offer sends, their message mapping and styles | `chooseSubject`, `researchOffer`, `MessageVm.clarification`, `MessageVm.offer` | verified |
| `frontend/src/components/thread/Thread.vue` | modify | Choose the research component; drop the old footer block | emits | verified |
| `frontend/src/i18n/labels.ts` | modify | English and Simplified Chinese research chrome | `t(lang, key)` | verified |
| `frontend/src/api/lifecycle.ts`, `components/thread/ReconnectBanner.vue` | modify | Research runs poll while active; banner without an attempt cap | `RequestLifecycle.resume` | verified |

### Blast radius

| Path | Why sensitive | Behavior that must stay intact |
|---|---|---|
| `api/schemas/sessions.py` | Shared client contract | Existing fields and `done` payload unchanged; new fields optional |
| `services/chat.py` | Every session send | Digest, follow-up, repeat, replay, `request_conflict`, typed "yes" and clarification replies |
| `stores/thread.ts`, `vm/run.ts` | Every live run | Digest cards, follow-up typewriter, cancel, reconnect |
| `stores/composer.ts` | Every send | Ask, deep dive, repeat, source selection |

## Workflow (for implementers)

1. This is the type-1 plan. Use **planning-subtasks** in Plan mode for `high` tasks, and for `medium` tasks only if the named unknown still needs decisions.
2. Follow each task's **TDD suitable** with **test-driven-development**.
3. Record equivalent changes in the changelog and continue. Pause for material ones.

## Subtasks

IDs continue after the research plan's R9.

### Slice 1 — Research you can read, steer, and reopen

**Exit:** Against a running API and the built web app: start research from an entry; the thread shows the research card; the structured answer appears and a citation opens its passage; "Read more sources" (on a limit-stopped record) adds a new reply; a saved-evidence question shows "not freshly checked" and no "read in this run"; after a reload every research message keeps its chip, link, structure, and actions; cancel then "Run again" restores the research chip and question. Checked in light and dark at 1280 and 390 width, with one Chinese entry and no console errors. Passing the tasks alone does not meet this.

#### R10 — Research answer view

- [x] **Do:** Expose each research reply's saved content as a structured, id-safe view, including saved-evidence replies, and fix the saved-evidence wording.
- **Consumes:** `ResearchRecord`, `ResearchAnswer`, `ResearchObservation`, `SourceOutcome`.
- **Produces:** `MessageOut.research_view: ResearchViewOut | None` on assistant messages:
  - `kind: "research" | "saved"`, `record_request_id`, `stop_reason`, `continuation_available`
  - `summary: str | None`, `documented[]`, `estimates[]`, `qualifications[]`, `unresolved_gap`, `limitations[]`
  - finding: `claim`, `assumptions[]`, `citations[] {source_number, passage_id}`
  - `sources[]`: `number`, `url`, `read: bool`, `outcome`, `completeness`, `relationship | None`, `publisher | None`, `retrieved_at | None`, `snapshot_at | None`, `reused: bool`, `passages[] {passage_id, text}` (only the passages a finding cites)
  - `evidence_at: datetime | None` (latest retrieval or snapshot time of reused evidence)
- **Acceptance:**
  - Every citation resolves to one listed source and passage. Source numbers are stable across reloads.
  - Repeated outcomes for the same URL, outcome, and completeness appear once. Failed, refused, and inaccessible sources have `read=false`, no passages, and no invented time or publisher.
  - Reused evidence has `reused=true`; a seeded digest excerpt keeps `relationship=None` and its snapshot time.
  - A record with no answer yields `summary=None`, empty findings, and the sources and limitations.
  - A saved-evidence reply persists its own answer (summary, findings, limitations, gap, stop reason) in the request interpretation; its view is rebuilt on load from the referenced record, with `kind="saved"` and `continuation_available=false`, and stays correct after reload. It survives a model failure (falls back to the saved answer) and never retrieves.
  - Saved-evidence reply text no longer says "Sources read in this run"; its sources are listed as reused.
  - A missing or malformed record reference has no view and keeps today's text.
  - Old research replies get a view without any data change.
- **Compatibility:** `MessageOut.research`, `done.research`, stored content of research replies, and the record schema are unchanged.
- **Blocked by:** —
- **Plan mode:** high (view shape, saved-reply persistence, message page size with passages)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_research_service.py tests/test_research_store.py tests/test_api_sessions.py tests/test_chat.py -q`

#### R11 — Research message identity, clarification, offer, unavailable

- [x] **Do:** Tell the client what each research message was, so chips, links, buttons, and recovery survive reload.
- **Consumes:** `request.interpretation`; R10's view builder only for record lookups.
- **Produces:** optional `MessageOut` fields:
  - `research_request` on the user and assistant message: `kind: "research" | "read_more" | "reanswer" | "continuation" | "saved_question"`, `target {digest_id, display_rank}`, `question` (the human question, never the record command), `retrieves: bool`, `language | None`, `continues_message_id | None`, `record_request_id | None`
  - `research_clarification` on the assistant message: `kind: "entry" | "variant" | "story"`, `choices[]`, `active: bool`, `language | None` (the target entry's, so R16's chrome follows it; None for an entry clarification)
  - `research_offer` on the assistant message: `target`, `question`, `active: bool`, `language | None`
  - `research_unavailable` on the assistant message: `"no_model" | "tokenizer" | "no_handoff"`
  - Regenerated frontend API types.
- **Acceptance:**
  - `research_request` exists as soon as the request is accepted, so it is present for active, cancelled, failed, and interrupted runs.
  - Explicit target, typed "research item 3", accepted "yes", and an answered clarification all project the real question and target.
  - `Continue` is `reanswer`; `Refresh` is `read_more`; any other continuation text is `continuation` with `retrieves` matching the dispatch. Rows written before this change derive the same from their stored submission.
  - `continues_message_id` is the earlier record's assistant message.
  - A saved-record question projects only the question and the record's target.
  - Clarification choices are exactly the saved pending subjects; an entry clarification has none. `active` is true only while it is the session's pending question.
  - The Ask reply no longer appends "Would you like me to research…"; `research_offer.active` is true only for the latest reply, and typed "yes" still starts research.
  - The unavailable cases save no record and project their code.
  - Non-research messages carry none of these fields.
- **Compatibility:** Submission comparison and replay unchanged. Clarification and unavailable reply text unchanged.
- **Blocked by:** R10
- **Plan mode:** medium (unknown: which existing tests and flows depend on the offer sentence)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_api_sessions.py tests/test_chat.py tests/test_research_service.py -q` and `cd frontend && npm run gen:api && npm run typecheck`

#### R12 — Composer scopes and continuation actions

- [x] **Do:** Make the next message's scope visible and removable, and replace "Continue research" with two honest actions.
- **Consumes:** R11 `target` and `language`; existing `DraftScope`.
- **Produces:** `RefChip` with a scope; `readMore(recordRequestId)`, `reanswer(recordRequestId)`; `askRecord(recordRequestId, ref)`.
- **Acceptance:**
  - Chips read "Ask · d… #… title", "Research · …", and "Saved research · re: …", told apart by text and icon, each with a specific remove label. No ids or command syntax appear.
  - Primary button: "Send" (ask), "Start research", "Ask" (saved). Helper line for research: reads the original source and approved docs, up to 6 reads, about 90 seconds. For saved: nothing is fetched.
  - Staging research or saved research keeps the typed draft. Removing a chip keeps it and returns to a plain message. Scopes are mutually exclusive.
  - Source checkboxes are disabled with a reason in research and saved scope, without layout jump.
  - `readMore` sends `Refresh` and `reanswer` sends `Continue`, each with `research_continuation_of`, leaving the draft and staged scope alone. A busy thread blocks them as today.
  - Entry and table actions use an icon distinct from search; three actions fit at 390 width.
- **Compatibility:** Send bodies for ask, deep dive, repeat, and research are unchanged.
- **Blocked by:** R11
- **Plan mode:** skip
- **TDD suitable:** partial
- **TDD suitable reason:** store and view-model behavior is test-first; spacing, icon, and 390 width are visual
- **Verification:** `cd frontend && npx vitest run src/stores/composer.test.ts src/vm/composer.test.ts src/components/composer && npm run typecheck`

#### R13 — Reload identity and recovery

- [x] **Do:** Keep research messages recognisable after reload and make recovery keep the research scope.
- **Consumes:** R11 fields; R12 chip and actions.
- **Produces:** `research_request.continuation_of` (API, regenerated types); `MessageVm.researchRequest`, `MessageVm.unavailable`; scope-aware `runAgain(messageId?)`; `ResearchUnavailable.vue`.
- **Acceptance:**
  - User messages keep their scope chip after reload and on the optimistic row. Saved-record questions show only the question. `read_more` and `reanswer` messages read as those actions, not "Refresh" or "Continue".
  - Replies keep the `re: #n` link, including when the target digest is on an older page (title falls back as follow-up targets do).
  - Cancelled research says no record was saved. "Run again" on a cancelled or failed `research` request restores the draft question and research chip without sending. For a saved question it restores the saved scope. For `read_more` or `reanswer` it repeats that action once.
  - Unavailable replies render as alerts: `tokenizer` offers "Try again" (resends the same research), `no_model` offers "Open Settings" on the Keys tab, `no_handoff` offers neither.
  - Run again on non-research messages is unchanged.
- **Blocked by:** R11, R12
- **Plan mode:** medium (unknown: how cancelled and failed live slots identify their originating request in `thread.ts`)
- **TDD suitable:** partial
- **TDD suitable reason:** mapping and recovery are test-first; alert appearance is visual
- **Verification:** `cd frontend && npx vitest run src/stores/thread.test.ts src/vm/session.test.ts src/components/thread/thread.test.ts`

#### R14 — Research running card

- [x] **Do:** Show that research or a saved-evidence answer is in progress, without inventing progress.
- **Consumes:** `started.intent`; R11 `research_request` for reopened sessions; R12 ref.
- **Produces:** a research mode in `RunVm`.
- **Acceptance:**
  - From `started` until the reply settles, the thread shows target, ticking elapsed time, and one line about what is being read ("Nothing is fetched." when `retrieves` is false). No percentages, steps, or per-source text.
  - The elapsed time is outside the polite live region. Reduced motion shows no moving indicator. Only the composer has Cancel.
  - Research reply deltas are not typed out in the card; the structured reply replaces it on settle.
  - Reconnect and reopening a session with an active research request show the same card. Elapsed time comes from the request start when known, otherwise it is omitted.
  - Research and saved-evidence runs keep polling while the server reports them active, up to about 3 minutes; other runs are unchanged.
  - A research clarification (`intent="clarify"`) and digest or follow-up runs behave as before.
  - The digest card headline reads "Collecting · n of m sources".
- **Blocked by:** R11, R12
- **Plan mode:** resolved (reopen intent and start time come from the last user row's `research_request` and `created_at`)
- **TDD suitable:** partial
- **TDD suitable reason:** run-state selection, polling, and card semantics are test-first; motion and layout are visual
- **Verification:** `cd frontend && npx vitest run src/vm/run.test.ts src/stores/thread.test.ts src/api/lifecycle.test.ts src/components`

#### R15 — Structured research reply

- [x] **Do:** Replace the Markdown block for research and saved-evidence replies with the prototype's structured answer.
- **Consumes:** R10 `research_view`; R11 `research_request.continues_message_id` and `language`; R12 actions.
- **Produces:** `vm/research.ts`, `ResearchReply.vue`, `ResearchSources.vue`.
- **Acceptance:**
  - Order: summary (no citation), Documented, Estimates (text badge and assumptions), Qualifications, Still unresolved, collapsed Sources and evidence with a count line, collapsed Limitations, footer.
  - Numbered citations open the passage inline with host and path and read time; keyboard and touch work, one open at a time, Escape closes and returns focus. No passage ids are shown.
  - Source rows show host and path (middle truncation, full URL in `title`), status, relationship, and short read time. Only read `http(s)` sources are links. Unread rows say they are not evidence of absence. Unsupported format is not labelled as read. Reused rows say "not freshly checked".
  - Source text and claims render as text, never as HTML.
  - The stop line appears once, and not at all for a normal stop. `continuation_available` shows "Read more sources" and "Re-answer from saved evidence" with helper text. "Ask about saved evidence" is always present.
  - A saved reply shows "From saved evidence · not freshly checked", a jump link, the evidence time, and "Ask another question about this research".
  - A reply with no answer shows an application-labelled summary of sources and outcomes, with no conclusion.
  - A continuation shows "Continues the research above" as a jump link, and a plain label when that message is not loaded.
  - Chrome follows the entry language. An assistant message without `research_view` renders as Markdown as today.
- **Compatibility:** The old footer block and its stop-reason table are removed from `Thread.vue`.
- **Blocked by:** R10, R11, R12
- **Plan mode:** high (view-model shape, citation disclosure and focus, narrow layout)
- **TDD suitable:** partial
- **TDD suitable reason:** mapping, disclosure behavior, and link rules are test-first; layout and themes are visual
- **Verification:** `cd frontend && npx vitest run src/vm src/components && npm run typecheck && npm run build`

#### R16 — Clarification and offer buttons

- [x] **Do:** Let the reader choose a subject or start offered research with one action.
- **Consumes:** R11 `research_clarification` and `research_offer`, including the `language` each one now carries; R12 composer store.
- **Produces:** `ResearchClarify.vue`, `ResearchOffer.vue`; `chooseSubject(text)`, `researchOffer(offer)`.
- **Acceptance:**
  - Variant and story choices are buttons, usable with 12 or more long titles and at 390 width. Choosing one sends that exact text. Variant ids are in mono.
  - Choices disable once the clarification is no longer active, and the chosen one is marked when the next user message matches it. An entry clarification keeps its text question only.
  - The semicolon list in the reply text is not shown twice.
  - "Research this question" starts research immediately with the offer's target and question. Only the active offer is enabled. Older replies that still contain the offer sentence render unchanged.
  - A busy thread blocks both.
- **Blocked by:** R11, R12
- **Plan mode:** skip
- **TDD suitable:** partial
- **TDD suitable reason:** sends and enablement are test-first; choice layout is visual
- **Verification:** `uv run pytest tests/test_api_sessions.py tests/test_chat.py -q` and `cd frontend && npx vitest run src/stores/composer.test.ts src/vm src/components && npm run typecheck`

## Order

R10 → R11 → R12 → then R13, R14, R15, R16 in any order → Slice 1 exit check. R15 carries the most new interface; do it first among the last four if the slice may be cut short.

## TDD note (implementation)

`yes` means strict red/green/refactor. `partial` applies it to the behavior named in the reason; check the rest in the browser against the prototype.

## Plan changelog

| Date | Change | Kind |
|------|--------|------|
| 2026-12-02 | Initial plan | — |
| 2026-12-03 | R10: passages carry only cited ones; saved replies store their answer and rebuild the view from the record; digest_store added to the file map | material (agreed) |
| 2026-12-03 | R12: also updates vm/session.ts, the Thread.vue footer and App.vue for the two actions and the saved-question entry ref; scoped sends skip the sources check | equivalent |
| 2026-12-03 | R13: research_request gains continuation_of so a failed read-more or re-answer can be repeated; adds ResearchUnavailable.vue; also touches composer, App.vue, RefChip, labels and CancelledReply | material (agreed) |
| 2026-12-03 | R13 ticked: live browser check passed except the tokenizer alert (component tests only) and the failed and interrupted states (not run live) | equivalent |
| 2026-12-03 | R14: research runs keep polling while active (about 3 minutes); also touches api/lifecycle.ts and ReconnectBanner | material (agreed) |
| 2026-12-03 | R14 ticked: live check passed for the live card, reload mid-run (card past 31 s, elapsed from the request row), cancelled research, digest headline, and 390 px dark; the saved-evidence card copy is covered by component tests only | equivalent |
| 2026-12-03 | R15: adds styles/research.css and the chev icon; sources start open on a reply with no answer; only a saved-question reply is labelled "Ask another question about this research", as in the prototype (a re-answer keeps "Ask about saved evidence") | equivalent |
| 2026-12-03 | R15 ticked: live check passed for documented and estimate answers (zh and en), citation open, Escape and focus return, no answer with and without a source, Read more, Re-answer, a saved question, jump links, reload, 390 px and dark, keyboard only; not run live: Limitations content, unread and unsupported source rows, a jump target that is not loaded (component tests only) | equivalent |
| 2026-12-04 | R16: `research_clarification` and `research_offer` gain an optional `language` (the target entry's) so their chrome follows the entry; also touches `services/session_service.py`, `api/schemas/sessions.py`, the generated API types, `vm/session.ts`, `stores/composer.ts`, `App.vue` and `styles/research.css` | material (agreed) |
| 2026-12-04 | R16 ticked: live check passed for a twelve-choice story question (long titles, scroll list, 390 and dark), a three-id variant question (mono), choosing by mouse and keyboard, the retired and marked list, reload, an Ask reply's offer starting its research, and the offer retiring after a later message and after reload; not run live: a busy thread refusing a click, an entry clarification, and an older offer still showing its stored sentence (tests only) | equivalent |
