# Implementation plan: Reliable local digest delivery (v2)

**Spec:** [2026-12-30-reliable-local-digest-delivery-design.md](../specs/2026-12-30-reliable-local-digest-delivery-design.md), extending [v1](../specs/2026-12-06-scheduled-digest-delivery-design.md)
**ADR:** [ADR-0017](../../adr/0017-local-scheduled-digest-delivery.md), [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md)
**Vocabulary:** [GLOSSARY.md](../../../GLOSSARY.md)
**Prototype:** OpenDesign project "AI News Research Agent", file `research-chat-prototype.html`, Settings > Schedule (v2 update of 2026-12-31). Not in this repository.
**Created:** 2026-12-31
**Goal scope:** A check runs at the scheduled minute, after sign-in, and every 15 minutes. The owner can see whether Windows automation works, what happened to today's digest, and what to do next. The spec's exclusions apply unchanged.

## Discovery notes

### Shared constraints

Every task inherits these, plus the v1 plan's shared constraints (limits, record-before-acting, secrets, "accepted by provider", local-only control).

- **No early work.** No trigger, login or manual request generates or sends before the due instant.
- **No force.** Nothing overrides eligibility, retry deadlines, attempt budgets, or Accepted/Unknown.
- **Verification is read-only.** Inspection and preview take no run lock, write nothing, and never execute an inspected action.
- **Unknown is not absent.** A task that cannot be read is never treated as missing or replaceable.
- **Windows is authoritative** for installed task state. No stored flag proves installation.
- **Upgrade safety:** no completed date reopens, no confirmation resets, no uncertain submission replays.

### Findings that shape tasks

Found by reading the code on 2026-12-31. None was reproduced by running it.

- **Turning the schedule off does not cancel today's delivery (T2).** `dispatch_scheduled` skips while disabled but leaves `retryable` slots, and neither it nor the runner consults `active_from`. Turning the schedule on again the same day can retry, or send for the first time, a digest saved before it was turned off. v2 forbids this.
- **A time edit already keeps an owed date.** `apply_schedule_edit` does this; only the UI needs to say so (T8).
- **The last check cannot tell who ran it (T7).** `mark_checked` records every real CLI check.
- **The setup script compares only the first trigger (T5).** `Get-NormalizedTaskState` reads `triggers[0]`.
- **A missing LLM already spends no attempt.** `_llm_unavailable_reason` runs before the attempt is recorded; offline deferral belongs at the same point (T6).
- **The v1 late-time warning is wrong under v2 (T8).** It tells the owner to choose 23:45 or earlier.

### Settled by this plan (delegated by the spec)

- **Inspection:** `Export-ScheduledTask` and `Get-ScheduledTaskInfo` through a bounded PowerShell subprocess; parsing is a pure function over the XML.
- **Automation identity:** a non-secret hash of executable, working directory, database path, marker and trigger set, passed in the task arguments. A check counts as background evidence only when it matches. A hand-typed copy of the full command would also count; this is accepted.
- **Ownership marker:** keep `[ai-news-agent:scheduled-digest:v1]` so v1 tasks are recognized and upgraded.
- **Manual execution:** the API starts the normal CLI as a detached process and records it in an execution row.
- **First-check window anchor:** the later of the task's registration date and the last automation-relevant schedule save, so verification never has to write.

## File map

Python paths are under `src/ai_news_agent/`. Created paths are provisional.

| Task | Path | Create/modify | Responsibility |
|------|------|---------------|----------------|
| T1 | `docs/superpowers/specs/2026-12-30-reliable-local-digest-delivery-design.md` | modify | Record spike results |
| T2 | `repositories/digest_store.py`, `app/fake_runtime_db.py` | modify | Schema 7 and v6 backup cleanup |
| T2 | `scheduling/models.py`, `scheduling/store.py`, `scheduling/runner.py`, `scheduling/timing.py` | modify | Delivery-closed date, automation state, execution rows, concurrent generation guard on disable, closed-date slot blocking |
| T2 | `delivery/dispatch.py`, `api/routers/schedule.py` | modify | Disable cancels today's delivery |
| T2 | `tests/test_schema_migration.py`, `tests/test_delivery_dispatch.py`, `tests/test_api_schedule.py`, `tests/test_scheduled_store.py`, `tests/test_scheduled_runner.py`, `tests/test_scheduled_timing.py`, `tests/test_history_store.py`, `tests/test_research_store.py`, `tests/test_source_settings.py` | modify | Schema 7, cancel-on-disable, and schema-version expectations |
| T3 | `scheduling/triggers.py`, `tests/test_scheduled_triggers.py` | create | Trigger times, coverage, identity |
| T4 | `scheduling/inspection.py`, `tests/test_task_inspection.py`, `tests/fixtures/task_*.xml` | create | Read the installed task |
| T5 | `scheduling/setup_script.py`, `tests/test_setup_script.py`, `README.md`, ADR-0017 | modify | v2 triggers and upgrade |
| T6 | `scheduling/connectivity.py`, `tests/test_connectivity.py` | create | Positive offline signal |
| T6, T7 | `scheduling/runner.py`, `cli.py` | modify | Deferral, blockers, origin, evidence |
| T8 | `api/routers/schedule.py`, `api/schemas/schedule.py` | modify | Coverage in status and preview |
| T8 | `frontend/src/vm/schedule.ts`, `stores/schedule.ts`, `components/settings/SchedulePanel.vue`, their tests | modify | Update and not-covered notices |
| T9 | `scheduling/doctor.py`, `tests/test_schedule_doctor.py` | create | Diagnostics and readiness |
| T10 | `api/routers/schedule.py`, `api/schemas/schedule.py`, `api/auth.py`, `scheduling/preview.py`, `tests/test_api_schedule.py` | modify | `/doctor`, `/run-due`, delivery-aware dry run |
| T8, T10 | `frontend/openapi.json`, `frontend/src/api/generated/*` | regenerate | |
| T11 | `frontend/src/vm/schedule.ts`, `stores/schedule.ts`, `components/settings/SchedulePanel.vue` and new child components, `styles/settings.css`, their tests | modify/create | The v2 tab |

## Blast radius

- `delivery/dispatch.py`: decides whether something is sent. A mistake duplicates or drops a message.
- `repositories/digest_store.py`: a failed upgrade must leave schema 6 usable and must not restore an older backup over newer data.
- `setup_script.py`: changes the owner's OS. An unrelated task is never overwritten.
- `api/auth.py`: new routes are local-only; existing rules are never relaxed.
- `runner.py`: all trigger types share it, including the 30-minute limit and midnight rules.

## Subtasks

Follow the slices and **Blocked by**, not task numbers: T8 (coverage notices) sits in Slice 2 so it ships with the new triggers.

### Slice 1 — Feasibility and safety

**Exit:** the trigger strategy is proven on Windows or returned for design review, and turning the schedule off can no longer lead to a later send.

#### T1 — Windows trigger spike

- [x] **Do:** With the owner's go-ahead, register a throwaway task against an isolated database and confirm the Windows behavior the design relies on.
- **Category:** other — live verification spike
- **Produces:** results in the spec: UTC-anchored daily triggers keep their UTC instant across a Windows timezone change and export with it; an `AtLogOn` trigger with a 60-second delay registers without elevation; the registration date can be set and read back; exported XML from a standard account. Sample XML saved as T4 fixtures, with account names replaced.
- **Acceptance:** Each item is recorded as confirmed, refuted or not tested. If UTC triggers or unelevated logon registration fail, stop and return to design review. The test task is removed and no other task is touched.
- **Blocked by:** —
- **TDD suitable:** no
- **TDD suitable reason:** real Task Scheduler behavior.
- **Plan mode:** skip
- **Verification:** the recorded results.

#### T2 — Schema 7 and cancel on disable

- [x] **Do:** Upgrade to schema 7, and make turning the schedule off cancel today's unfinished delivery for good.
- **Category:** backend — migration + dispatch safety
- **Produces:** `scheduled_runs.delivery_closed_at`; an `automation_state` row (background and manual check times, background outcome, redacted reason and duration, blocker and its time, automation identity, config change time); a `check_executions` table.
- **Acceptance:** First, a failing test for each case: disable with a `retryable` slot then re-enable the same day; disable after generation but before any submission then re-enable. Neither sends. Disabling marks retryable slots `cancelled` with a reason and closes the date for every channel, including channels with no slot. `accepted` and `unknown` slots are unchanged. A submission already in flight is recorded normally. A schema 6 database upgrades with data intact and a schema 6 backup. Dry run still reads schema 6 without upgrading.
- **Blocked by:** —
- **TDD suitable:** yes (strict one-by-one for the two bug cases)
- **Plan mode:** high (migration; where the closed flag is checked relative to submission)
- **Verification:** `uv run pytest tests/test_schema_migration.py tests/test_delivery_dispatch.py tests/test_api_schedule.py tests/test_scheduled_runner.py -q`, then `uv run pytest -q`.

### Slice 2 — Precise triggers and honest coverage

**Exit:** the generated task covers the saved minute, and the app says when the installed task does not. **T5 and T8 are released together** (spec sequencing requirement).

#### T3 — Trigger plan and coverage

- [ ] **Do:** Compute the triggers a schedule needs and compare them with what is installed.
- **Category:** backend — pure scheduling rules
- **Consumes:** `effective_due_instant`.
- **Produces:** `plan_triggers(schedule, today) -> TriggerPlan` (distinct UTC times over 400 local dates, periodic, login delay); `coverage(plan, installed) -> ok | late | missed | none | unknown`; `automation_identity(...)`.
- **Acceptance:** First reproduce the v1 gap: 23:55 has no quarter-hour check before midnight. Then 08:07, 23:55 and 23:59 are covered. DST zones yield both UTC times; a gap and a repeat match the timing engine. `missed` means no installed trigger covers the time and no periodic check remains before midnight. Unreadable input is `unknown`, never `ok`.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_scheduled_triggers.py tests/test_scheduled_timing.py -q`.

#### T4 — Task inspection

- [ ] **Do:** Read the installed task without changing anything.
- **Category:** backend — Windows boundary
- **Produces:** `inspect_task(runner) -> InstalledTask | Missing | Unreadable`, holding ownership, enabled state, principal, action, all triggers, settings, registration date and next run time.
- **Acceptance:** From fixtures: v1 task, v2 task, unrelated task, disabled task, missing task. A permission error, timeout, non-Windows platform or malformed XML is `Unreadable`. Inspected values are never executed or interpolated into a command.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** medium (distinguishing "not found" from "cannot read" across Windows languages)
- **Verification:** `uv run pytest tests/test_task_inspection.py -q`.

#### T5 — v2 setup script

- [ ] **Do:** Register the scheduled, login and periodic triggers on one task, and upgrade a v1 task with consent.
- **Category:** other — PowerShell + docs
- **Consumes:** T3 plan and identity.
- **Produces:** `generate_setup_script(executable, working_directory, db_path, plan)`; task arguments carry `--automation-id`.
- **Acceptance:** Compares the complete trigger set and action. Identical task: no-op. v1 or mismatched task: shows the difference and asks; declining changes nothing. Unrelated or unreadable task: refused. Sets the registration date. Exports the prior recognized task before replacing it and prints how to restore it. Keeps v1 quoting guarantees and interactive limited execution, battery settings, no wake, ignore-new and the 30-minute limit. README and ADR-0017 describe the three triggers.
- **Blocked by:** T3
- **TDD suitable:** partial
- **TDD suitable reason:** content, quoting and comparison logic are testable; registration is checked in T12.
- **Plan mode:** medium (comparing multiple triggers reliably)
- **Verification:** `uv run pytest tests/test_setup_script.py -q`, including a PowerShell parse.

#### T8 — Coverage notices

- [ ] **Do:** Show what a schedule edit means for the installed task.
- **Category:** mixed — API + frontend
- **Consumes:** T3 coverage, T4 inspection.
- **Produces:** coverage and required trigger time in `/status` and `/preview`; the notices with prototype anchors `schedule-coverage-preview`, `schedule-task-update`, `schedule-not-covered`, `schedule-late-time`. The script route passes the plan to T5.
- **Acceptance:** The update notice appears only after time or timezone changes that the task does not cover. Not-covered replaces it, not adds to it. 23:46–23:59 warns that no recovery check remains, without telling the owner to change the time; the v1 copy is removed. An owed date shows "already due, saving doesn't cancel it". Saving while off warns that a pending retry will be cancelled. Unknown coverage never reads as covered. Remote callers get no task details.
- **Blocked by:** T3, T4
- **TDD suitable:** partial
- **TDD suitable reason:** states and payloads are testable; layout is compared with the prototype.
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_api_schedule.py -q`; `npm --prefix frontend run test -- schedule`; `npm --prefix frontend run typecheck`.

### Slice 3 — Recovery behavior and evidence

**Exit:** offline checks spend nothing, and background and manual checks are recorded separately.

#### T6 — Offline deferral and blockers

- [ ] **Do:** Defer network work only when the machine is positively offline.
- **Category:** backend — runner
- **Consumes:** T2 `automation_state`.
- **Produces:** `probe_connectivity() -> online | offline | unknown`; blocker records for offline and unavailable credentials.
- **Acceptance:** Two offline checks followed by an online one spend no attempt on the first two and generate on the third. Offline delivery consumes no submission attempt. Unknown connectivity runs normally. Reconciliation and missed-date accounting still happen offline. Loss after submission starts is still handled as `unknown`. A blocker clears when the condition does. No external request is made to test connectivity.
- **Blocked by:** T2
- **TDD suitable:** yes
- **Plan mode:** medium (which Windows signal is conclusive)
- **Verification:** `uv run pytest tests/test_connectivity.py tests/test_scheduled_runner.py tests/test_delivery_dispatch.py -q`.

#### T7 — Check evidence

- [ ] **Do:** Record what each real check was and did.
- **Category:** backend — CLI
- **Consumes:** T2 state, T3 identity.
- **Produces:** `scheduled-run --automation-id <id> --execution-id <id>`; background evidence when the automation id is present, manual otherwise.
- **Acceptance:** A CLI call without an id never updates background evidence. A stale id is recorded but does not count. `last_checked_at` keeps its meaning. A lock collision resolves an execution row to "already running". A killed check does not stay "running". v1 task arguments still work.
- **Blocked by:** T2, T3
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_scheduled_cli.py tests/test_scheduled_lock.py -q`.

### Slice 4 — Doctor, manual run and the v2 tab

**Exit:** in the browser with fake providers and a faked Windows boundary, every prototype state is reachable from real data.

#### T9 — Schedule Doctor and readiness

- [ ] **Do:** Turn inspection and stored evidence into diagnostics and one readiness state.
- **Category:** backend — pure evaluation
- **Consumes:** T3, T4, T6, T7.
- **Produces:** `diagnose(...) -> [Diagnostic(code, group, status, observed_at, summary, fix)]`; `readiness(...)` with the spec's six states, first match wins.
- **Acceptance:** Covers scenarios A15–A18. Never Ready for a missing, disabled, unrelated, mismatched or unreadable task, for evidence older than 45 minutes, or without an Active channel. Repeating verification does not restart the first-check window. A retry pending or Unknown stays visible while Ready. No secret or raw provider text.
- **Blocked by:** T3, T4, T7
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_schedule_doctor.py -q`.

#### T10 — Doctor, preview and run-due API

- [ ] **Do:** Expose diagnostics, a delivery-aware preview and a normal manual run.
- **Category:** mixed — API + auth
- **Consumes:** T7, T9.
- **Produces:** `GET /doctor`; extended `GET /dry-run` and `GET /status`; `POST /run-due` returning 202 with an execution id, observable through status.
- **Acceptance:** 409 when a check is known to be active or in fake mode, 403 for non-loopback or bad token, 422 for invalid local configuration. The request body accepts no path, command, destination or override. A saved digest with an eligible retry is previewed as delivery work. The check continues if the client disconnects. Preview and doctor change nothing. Existing fields keep their meaning.
- **Blocked by:** T9
- **TDD suitable:** yes
- **Plan mode:** high (starting a process from the API; detecting an active run without making a real check skip)
- **Verification:** `uv run pytest tests/test_api_schedule.py tests/test_scheduled_cli.py tests/test_access_token.py -q`, then `npm --prefix frontend run gen:api:spec` and `gen:api`.

#### T11 — The v2 Schedule tab

- [ ] **Do:** Build the rest of the prototype, without demo controls.
- **Category:** frontend
- **Consumes:** T8, T10.
- **Produces:** anchors `schedule-readiness`, `schedule-readiness-action`, `schedule-setup-steps`, `schedule-verify`, `schedule-doctor-results`, `schedule-run-due`, `schedule-run-due-confirm`, `schedule-run-due-result`; the added status facts; existing anchors unchanged, including `schedule-stale-warning`, `schedule-stale-setup`, `schedule-dry-run`.
- **Acceptance:** One readiness state with at most one action. The guide shows until setup completes; downloading the script never completes it. Passing doctor groups collapse. Run due work now needs inline confirmation. Remote view is read-only without doctor, script or run actions. Keyboard operable, announced changes, no page scroll at 400 px, both themes.
- **Blocked by:** T8, T10
- **TDD suitable:** partial
- **TDD suitable reason:** states, gating and payloads are testable; layout and theme are compared with the prototype.
- **Plan mode:** medium (splitting `SchedulePanel.vue`)
- **Verification:** `npm --prefix frontend run test`; `npm --prefix frontend run typecheck`; browser comparison at 1280 and 400 px.

### Slice 5 — Live verification

#### T12 — Windows release checks

- [ ] **Do:** Run the spec's live Windows checks with an isolated database and an authorized test task.
- **Category:** other — manual verification
- **Acceptance:** Every item under "Live Windows" in the spec is recorded, including non-quarter-hour and 23:5x execution, sign-in delay, wake, locked and battery operation, upgrade from v1, restore and removal. Fake providers unless the owner authorizes real ones; v1's T16 stays separate and still open.
- **Blocked by:** T5, T11
- **TDD suitable:** no
- **TDD suitable reason:** real Windows scheduling.
- **Plan mode:** skip
- **Verification:** recorded checklist; `uv run pytest -q` and `npm --prefix frontend run test` pass.

## Plan changelog

| Date | Change | Kind |
|------|--------|------|
| 2026-12-31 | Initial plan | — |
| 2026-12-31 | T2: guard concurrent generation admission on disable; cover schema-7 fake backup cleanup and affected store tests | File map |
| 2026-12-31 | T2: add scheduling/timing.py and tests/test_scheduled_timing.py so closed-date slot blocking matches runner and dry_run | File map |
