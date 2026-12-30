# Implementation plan: Local scheduled digest delivery

**Spec:** [2026-12-06-scheduled-digest-delivery-design.md](../specs/2026-12-06-scheduled-digest-delivery-design.md)
**ADR:** [ADR-0017](../../adr/0017-local-scheduled-digest-delivery.md); also relies on [ADR-0013](../../adr/0013-global-source-profiles.md), [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md), [ADR-0015](../../adr/0015-targeted-followups-and-request-identity.md)
**Vocabulary:** [GLOSSARY.md](../../../GLOSSARY.md)
**Prototype:** OpenDesign project "AI News Research Agent", file `research-chat-prototype.html` (Schedule tab, History scheduled tag, scheduled chat). Do not use `-v1` or `-v2`. It is not in this repository.
**Created:** 2026-12-20 (revised 2026-12-21)
**Goal scope:** A Windows Task Scheduler check runs `ai-news-agent scheduled-run` every 15 minutes. It generates at most one digest per local date and delivers it to email, WeCom, and gated WhatsApp, with local Settings controls and an on-demand chat. The spec's out-of-scope list applies unchanged.

## Discovery notes

### Shared constraints

Every task inherits these. Include them when handing off a task separately.

- **One digest per date:** at most one usable scheduled digest per local date, and at most one accepted delivery per `(scheduled_date, channel)`.
- **Limits:** 30 minutes per invocation; 2 generation attempts per date; 3 delivery attempts per channel, at least 15 then 60 minutes apart, or longer if the provider asks.
- **Date boundary:** no work starts after the scheduled date ends. An invocation already running at midnight may finish, including its first delivery attempts, under its original date. It may not start a delivery retry.
- **Record before acting:** a generation attempt is recorded before collection starts, and a delivery attempt is recorded as `submitting` before the provider is called. A later check that finds `submitting` left behind marks it `Unknown`.
- **Missing LLM does not use an attempt** (agreed 2026-12-21; the spec is silent). When the LLM is unset or unreadable, the check records that reason, exits non-zero, collects nothing, and leaves the attempt budget intact. Later checks on the same date look again.
- **Context isolation:** no scheduled run, including an empty or failed one, may become Shared-interface context.
- **Secrets:** no secret value in any response, log, record, error, script, or task argument. An unreadable saved secret never falls back to the environment.
- **Wording:** "accepted by provider", never "delivered".
- **Local-only control:** every schedule and delivery write, test, confirmation, dry run, and script request needs a loopback client, plus the owner token when one is configured.
- **Unchanged behavior:** interactive digests, the `digest` command, ordinary conversations, history search, and `dN:rN` references work as before. `tests/test_layer_imports.py` stays green.

### Findings that shape tasks

- **Failures can look like quiet days (T4).** A connector that raises lands in `DigestResult.errors`, not `warnings`, and `collection_outcome` reads only warnings. Used alone, it would report a crashed source as `no_eligible`. Errors are also not persisted, so a later delivery retry could not name the failed source.
- **Empty runs are saved (T1, T4).** The workflow persists a run and digest even with zero entries and `session_id` NULL. The scheduled marker must be written in the same transaction as the bundle, not added afterwards.
- **No existing setting gives the Juya cap (T4).** `juya_item_count_all` lifts both the collection and ranking limits. Turning it off limits collection too, so the omitted count is lost. A scheduled request needs "collect all, select 20".
- **An async timeout does not stop summarizing (T4).** `summarize_items_node` is synchronous and runs in a worker thread, and one LLM call may wait 600 seconds. `asyncio.run` also waits for that thread on exit.
- **Opening the store writes (T3).** `DigestStore.init_schema()` migrates the database, so `--dry-run` cannot call it.
- **Migration backups are listed by version (T1).** `init_schema` backs up only from versions 1 and 3. `_ensure_backup` keeps an existing backup file, and `_restore_backup` would copy a stale one over live data.
- **Working directory matters (T11).** `.env` lookup and the default log path both use the current directory, so the task must set it to the one the service uses.
- **Targeted follow-up needs a session request (T12).** `resolve_session_entry` accepts a digest only if its run id appears in the session's `session_requests`.
- **The loopback rule is skipped when a token is set (T10).** `OwnerAccessMiddleware` checks loopback only in tokenless mode, and only for `PUT` and `DELETE` under `/settings/credentials`.

### Reuse and settled choices

- `run_digest` in `graph/workflow.py` has no FastAPI dependency. `_run_digest_command` in `cli.py` already composes store, settings, credentials, connectors, and model.
- **Lock:** `filelock`, already locked through `huggingface-hub`. Declare it directly.
- **Time zones:** `tzdata`, already locked. Declare it directly, because Windows has no system zone database.
- **Transports are synchronous:** standard-library `smtplib` for email and `httpx.Client` for WeCom and Twilio. No Twilio SDK.
- **Channel settings:** one `delivery_channels` row per channel, separate from the schedule row.

## File map

Python paths are under `src/ai_news_agent/`. Existing paths were read on 2026-12-21; all created paths are provisional.

| Task | Path | Create/modify | Responsibility and public surface |
|------|------|---------------|-----------------------------------|
| T1 | `repositories/digest_store.py` | modify | Schema 6, scheduled marker on `runs`, exclusion from both latest-context queries |
| T1 | `graph/workflow.py`, `graph/state.py`, `graph/nodes/persist_render.py` | modify | Pass optional `scheduled_date` from `run_digest` to `save_digest_bundle` |
| T1 | `scheduling/models.py`, `scheduling/store.py` | create | `DigestSchedule`, `ChannelConfig`, `ScheduledRun`, `DeliveryRecord`, `ScheduleStore` |
| T1 | `tests/test_schema_migration.py`, `tests/test_source_settings.py`, `tests/test_history_store.py` | modify | Schema 6 cases; existing assertions of version 5 |
| T1 | `tests/test_scheduled_store.py` | create | Store and isolation tests |
| T2 | `scheduling/timing.py`, `tests/test_scheduled_timing.py` | create | Due rules |
| T2, T3 | `pyproject.toml`, `uv.lock` | modify | Direct `tzdata` (T2) and `filelock` (T3) dependencies |
| T3 | `scheduling/lock.py`, `scheduling/preview.py`, `tests/test_scheduled_lock.py`, `tests/test_scheduled_cli.py` | create | `acquire_run_lock`, `dry_run` / `DryRunResult`; command contract tests |
| T3, T4 | `cli.py` | modify | `scheduled-run` (T3); composition helper extracted from `_run_digest_command` (T4) |
| T4 | `scheduling/request.py`, `scheduling/runner.py`, `tests/test_scheduled_runner.py` | create | `build_scheduled_request`, `run_scheduled_check` |
| T4 | `request.py`, `ranking.py`, `source_settings.py`, `graph/nodes/rank.py`, `graph/state.py`, `graph/nodes/collect.py` | modify | Select a capped number of Juya stories from an uncapped collection (skipping interactive confirmation only for enforced caps); preserve sanitized scheduled connector failure identity |
| T5 | `delivery/__init__.py`, `delivery/channel.py`, `delivery/dispatch.py`, `tests/test_delivery_dispatch.py` | create | Channel contract, dispatch, and tests |
| T5 | `scheduling/store.py` | modify | Atomic destination-change cancellation/confirmation reset and scoped delivery record queries |
| T6 | `delivery/render.py`, `tests/test_delivery_render.py` | create | Per-channel renderers |
| T7 | `credentials.py`, `credential_health.py` | modify | Delivery secrets and their health |
| T7 | `tests/test_delivery_credentials.py` | create | Credential tests |
| T8a | `delivery/email.py`, `tests/test_delivery_email.py` | create | `EmailChannel` |
| T8b | `delivery/wecom.py`, `tests/test_delivery_wecom.py` | create | `WeComChannel` |
| T8c | `delivery/whatsapp.py`, `tests/test_delivery_whatsapp.py` | create | `WhatsAppChannel` |
| T9 | `scheduling/runner.py`, `cli.py` | modify | Dispatch after persistence; exit codes |
| T10 | `api/auth.py`, `api/app.py`, `api/deps.py`, `services/composition.py` | modify | Loopback rule, router, and store wiring |
| T10 | `api/routers/schedule.py`, `api/schemas/schedule.py`, `tests/test_api_schedule.py` | create | `/api/v1/schedule` |
| T11 | `scheduling/setup_script.py`, `scheduling/__init__.py`, `tests/test_setup_script.py` | create / modify | `generate_setup_script` and package re-export |
| T11 | `README.md` | modify | Windows setup section |
| T12 | `services/scheduled_chat.py`, `tests/test_scheduled_chat.py` | create | Start and continue chat |
| T12 | `repositories/digest_store.py`, `repositories/unit_of_work.py`, `api/routers/history.py`, `api/routers/sessions.py`, `api/schemas/history.py`, `history.py`, `history_search.py`, `services/digest_views.py`, `api/schemas/digests.py` | modify | Chat route, scheduled tag, scheduled and collection times |
| T10, T12 | `frontend/openapi.json`, `frontend/src/api/generated/*` | regenerate | OpenAPI spec and client for the new routes |
| T13 | `frontend/src/vm/schedule.ts`, `frontend/src/stores/schedule.ts`, and their tests | create | `ScheduleVm`, `useScheduleStore` |
| T14 | `frontend/src/components/settings/SchedulePanel.vue`, `ChannelCard.vue`, and their tests | create | Schedule tab |
| T14 | `frontend/src/components/settings/SettingsDialog.vue`, `frontend/src/components/settings/settings-dialog.test.ts`, `frontend/src/styles/settings.css`, `frontend/src/stores/settings.ts`, `frontend/src/components/ui/AppIcon.vue` | modify | Tab entry, styles, tab union, and schedule/channel icons |
| T15 | `frontend/src/components/history/HistoryPanel.vue`, `frontend/src/stores/history.ts`, `frontend/src/vm/history.ts`, `frontend/src/styles/history.css` | modify | Scheduled tag, Start chat, Continue chat |
| T15 | `frontend/src/components/thread/DigestReply.vue`, `Thread.vue`, `format.ts`, `frontend/src/stores/thread.ts`, `frontend/src/vm/digest.ts`, `frontend/src/styles/thread.css`, `frontend/src/components/composer/Composer.vue`, `frontend/src/App.vue`, `frontend/src/i18n/labels.ts`, and their tests | modify | Times, highlight, latest-context notice in composer dock, and wiring |
| T15 | `src/ai_news_agent/repositories/digest_store.py`, `session_store.py`, `session_records.py`, `src/ai_news_agent/api/schemas/digests.py`, `sessions.py`, `src/ai_news_agent/api/routers/sessions.py`, `frontend/openapi.json`, `frontend/src/api/generated/`, `frontend/src/vm/schedule.ts`, `frontend/src/components/settings/SchedulePanel.vue`, `ChannelCard.vue`, `SettingsDialog.vue`, `frontend/src/styles/settings.css`, and their tests | modify | Schedule zone on digest views, scheduled digest id on sessions, zone-aware times, Settings review fixes |

## Blast radius

- `repositories/digest_store.py`: a failed upgrade must leave the version 5 database usable and never restore an older backup over newer data. The service and a scheduled check may both try to upgrade at once.
- `graph/`, `ranking.py`, and `source_settings.py`: shared by every digest. New inputs are optional and default to current behavior; interactive Juya-all confirmation and non-scheduled error/warning behavior stay unchanged.
- `cli.py`: `digest` keeps its flags, messages, and exit codes through the extraction.
- `credentials.py`: adding names to the shared known-name set must not make them writable through `/settings/credentials/{name}`, which a remote token holder can use.
- `api/auth.py`: the new rule adds a restriction and never relaxes an existing one (ADR-0014).

## Subtasks

Backend first, because its recovery rules limit what the UI can promise.

### Slice 1 — Scheduled run engine

**Exit:** with fake connectors, a fake LLM, and a temporary database, repeated `scheduled-run` checks across a simulated day save exactly one scheduled digest. Lock, catch-up, midnight, and attempt rules hold, CLI follow-up context is unchanged, and `--dry-run` changes nothing. No delivery yet.

#### T1 — Schedule storage and scheduled marker

- [x] **Do:** Upgrade the database to schema 6, store the schedule and its records, and mark scheduled runs so they never become CLI follow-up context.
- **Category:** backend — schema migration + store
- **Consumes:** `DigestStore.init_schema`, `save_digest_bundle`, `run_digest`.
- **Produces:**
  - `runs.scheduled_date` (NULL for every other run), written in the bundle transaction through `run_digest(..., scheduled_date=None)`.
  - Tables `digest_schedule` (one row, with `active_from` and `last_checked_at`), `delivery_channels` (per channel: enabled, non-secret settings, destination fingerprint, confirmed time), `scheduled_runs` (keyed by date: status, generation attempts, run id, collection time, failed sources, Juya omitted count, reason), `delivery_records`, and `scheduled_chats` (run id to session id).
  - `ScheduleStore`, plus a lookup of a date's usable digest by its marker.
- **Acceptance:** A version 5 database upgrades with data intact and a version 5 backup. A failure leaves it at version 5 with current data, even when an older backup file exists. Two processes upgrading at once both succeed. A fresh database starts at version 6. A scheduled run, including one with zero entries, never appears in `get_latest_digest`, `get_latest_followup_context`, or `_latest_run_id`. Its entries still appear in history search with working `dN:rN` references. Deleting a chat session removes its `scheduled_chats` row and leaves the digest.
- **Compatibility:** upgrades from versions 1 to 4 and fake-mode database copies still work.
- **Blocked by:** —
- **TDD suitable:** yes
- **Plan mode:** high (migration and shared queries on core data)
- **Verification:** `uv run pytest tests/test_schema_migration.py tests/test_scheduled_store.py tests/test_followup_context.py tests/test_history_search.py -q` passes, then `uv run pytest -q` passes.

#### T2 — Due-time rules

- [x] **Do:** Compute when a date is due, when the next digest is due, and whether work may start.
- **Category:** backend — scheduling + timezone rules
- **Consumes:** T1 `DigestSchedule`, `ScheduledRun`.
- **Produces:** `effective_due_instant(schedule, local_date)`, `is_due(schedule, runs, now)`, `next_due(schedule, runs, now)`, `can_start(schedule, scheduled_date, now)`, and `apply_schedule_edit(old, new, runs, now)`, which returns the new `active_from` and any date still owed.
- **Acceptance:** A spring-forward gap uses the first valid instant after it; a fall-back repeat uses the first occurrence; a date never runs twice. Enabling a schedule, or changing its time or timezone, never makes an already-past time due. A date already owed before a time or timezone edit is still caught up on the same date, and counts as that date's only digest even if the new time is later that day; `next_due` reflects this. Disabling stops owed work. A date with no check before midnight becomes missed. The saved timezone wins over the Windows timezone.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_scheduled_timing.py -q` passes, including Asia/Shanghai and a timezone with DST.

#### T3 — `scheduled-run` command and run lock

- [x] **Do:** Add the command, its argument checks, dry run, and the single-invocation lock.
- **Category:** backend — CLI + lock + dry run
- **Consumes:** T1 `ScheduleStore`; T2 `is_due`, `next_due`.
- **Produces:** `ai-news-agent scheduled-run --db-path <absolute-path> [--dry-run]`; `acquire_run_lock(db_path)`, nonblocking and held for the whole invocation; `dry_run(db_path, *, now) -> DryRunResult` in `scheduling/preview.py` (reused by T10); `last_checked_at` updated by every real check that gets the lock.
- **Acceptance:** A second overlapping invocation exits 0 without doing work. Killing the holder releases the lock while the file stays on disk. A missing, relative, or nonexistent `--db-path` exits non-zero with a clear message and creates no database. Not due or disabled exits 0. `--dry-run` takes no lock, leaves the database unchanged, and says whether a run is due and why; on a database from before schema 6 it reports that no schedule exists and does not upgrade it. There is no `--force`.
- **Compatibility:** other commands are unchanged.
- **Blocked by:** T1, T2
- **TDD suitable:** yes
- **Plan mode:** medium (how to read the database for a dry run without triggering the upgrade in `init_schema`)
- **Verification:** `uv run pytest tests/test_scheduled_lock.py tests/test_scheduled_cli.py tests/test_cli.py -q` passes, including a subprocess kill test.

#### T4 — Scheduled generation

- [x] **Do:** Generate and save the due date's digest within the attempt and time limits.
- **Category:** backend — runner + ranking + CLI extraction
- **Consumes:** T1 store and marker; T2 `can_start`; T3 lock and command; live `SourceSettingsService` profiles and language.
- **Produces:** `build_scheduled_request` (schedule sources and topic, live counts and language, Juya stories); `run_scheduled_check(...) -> CheckOutcome` with one of `not_due`, `quiet`, `generated`, `failed(reason)`; a `scheduled_runs` row holding the collection time, failed sources, and Juya omitted count.
- **Acceptance:**
  - Any entries make the digest usable, and failed sources are named whether they came from warnings or errors. No entries with any source failure or error is a transient failure. No entries and no failure is a quiet day that ends the date.
  - A third check after two transient failures does not collect. A crash during generation counts as one attempt.
  - A crash after the digest is saved but before the run row is updated reuses that digest.
  - A hung collection or summary ends the process by 30 minutes, records a failure, and frees the lock.
  - Under **Juya all** with 34 eligible stories, 20 are summarized by normal ranking and 14 are recorded as omitted, with no confirmation prompt.
  - Changing a global item count or the output language changes the next digest without editing the schedule.
  - A check that starts at 23:50 finishes under its original date.
- **Compatibility:** interactive **Juya all** still asks for confirmation above 20 stories.
- **Blocked by:** T3
- **TDD suitable:** partial
- **TDD suitable reason:** new generation behavior is test-first. The `cli.py` extraction preserves behavior and is covered by `tests/test_cli.py` before and after.
- **Plan mode:** high (hard time limit across worker threads; shared request and ranking types)
- **Verification:** `uv run pytest tests/test_scheduled_runner.py tests/test_ranking.py tests/test_source_settings.py tests/test_workflow.py tests/test_cli.py -q` passes.

### Slice 2 — Delivery

**Exit:** with fake SMTP, WeCom, and Twilio servers, spec scenarios 1 to 5 and 11 to 18 hold through the real `scheduled-run` command, except those parts that need Settings.

#### T5 — Channel contract and dispatch rules

- [x] **Do:** Define what a channel returns and decide when each channel may send, retry, or stop.
- **Category:** backend — delivery contract + dispatch
- **Consumes:** T1 `delivery_channels`, `delivery_records`; T2 `can_start`.
- **Produces:**
  - `SendResult`: `accepted(message_id | None)`, `retryable(retry_after | None)`, `permanent`, or `unknown`, plus a redacted error and an `auth_rejected` flag.
  - `DeliveryChannel` with `readiness(config)` (`ready`, `not_ready(reason)`, or `unreadable`) and `send(message, destination) -> SendResult`, plus a registry channels join.
  - `dispatch_scheduled(...)`, `send_test(channel)`, and `confirm_test(channel)`.
- **Acceptance:** Repeated checks never resend an accepted message. Retries follow the shared limits, stop at the end of the date, and reuse the saved digest. A leftover `submitting` record becomes `Unknown`, which is never retried or resent. Changing a destination cancels that channel's pending retry, sends to neither address that day, and clears confirmation; the destination is checked again just before a retry is submitted. Unconfirmed, not-ready, and unreadable channels are skipped without blocking others. A test uses a fixed sample, gets its own record, is never retried, and leaves the scheduled slot free. Confirmation requires an accepted test of the current destination.
- **Blocked by:** T1, T2
- **TDD suitable:** yes
- **Plan mode:** high (crash points around submission decide whether a duplicate can be sent)
- **Verification:** `uv run pytest tests/test_delivery_dispatch.py -q` passes with a fake channel and clock.

#### T6 — Message renderers

- [x] **Do:** Turn a saved digest, or the fixed sample, into each channel's message.
- **Category:** backend — per-channel message rendering
- **Consumes:** saved digest entries with display ranks; T1 `scheduled_runs` times, failed sources, and omitted count.
- **Produces:** `render_email` (HTML and plain text), `render_wecom`, `render_whatsapp` (template variables), `sample_message(channel)`, and the constant `WECOM_MARKDOWN_MAX_BYTES`.
- **Acceptance:** Email holds the full digest. Compact messages take one headline per source before a second from any source and keep saved ranks. WeCom stays within its limit in UTF-8 bytes, including Chinese text, drops whole items only, and keeps source links. Entries left out for size are counted separately from stories left out by the Juya cap (15 and 14 in spec scenario 11). HTML and Markdown characters from sources appear as plain text and cannot add links. Partial digests name the failed sources. The scheduled date and collection time are distinct. WhatsApp carries no link.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** medium (the WeCom byte limit and the Twilio template's variable shape; check provider docs, keep them configurable, confirm in T16)
- **Verification:** `uv run pytest tests/test_delivery_render.py -q` passes.

#### T7 — Delivery credentials

- [x] **Do:** Store the four delivery secrets and report their health.
- **Category:** backend — credentials + health
- **Consumes:** `CredentialsProvider`, `CredentialHealthStore`; T1 `delivery_channels`.
- **Produces:** `DELIVERY_CREDENTIAL_NAMES` (`SMTP_PASSWORD`, `WECOM_WEBHOOK_URL`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`); health sources `smtp`, `wecom`, and `twilio`; an SMTP password authorization tied to host and port.
- **Acceptance:** Each secret saves, resolves, and deletes like existing ones. An unreadable secret blocks only its own channel. An SMTP password saved for one host and port is not used with another until it is entered again. For an environment-supplied `SMTP_PASSWORD`, only the first explicit local setup with a complete `(host, port)` may bind it without copying it into SQLite; changing host or port requires an explicitly re-entered nonblank password in the same edit (saved as an encrypted override replacing the binding); deleting a saved override restores env resolution but invalidates the prior binding so an old env password cannot inherit a replacement server. An authentication rejection marks health; a timeout does not.
- **Compatibility:** existing credential status output is unchanged, and `/settings/credentials/{name}` still answers 404 for the four new names.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** medium (how an `SMTP_PASSWORD` supplied by the environment is authorized again after a host change)
- **Verification:** `uv run pytest tests/test_delivery_credentials.py tests/test_credentials.py tests/test_api_settings.py -q` passes.

#### T8a — Email channel

- [x] **Do:** Send email through the owner's SMTP server over verified TLS.
- **Category:** backend — SMTP transport
- **Consumes:** T5 `DeliveryChannel`, `SendResult`; T6 `render_email`; T7 `SMTP_PASSWORD` and its authorization.
- **Produces:** `EmailChannel`, registered as `email`. Settings: host, port, TLS mode, username, sender, and one recipient.
- **Acceptance:** Implicit TLS and required STARTTLS both work. Plaintext, a server without STARTTLS, and an invalid certificate are refused before the password is sent. A fake server covers acceptance, temporary and permanent rejection, authentication rejection, and a connection lost after the message was submitted (`unknown`). Header values from source content cannot add headers.
- **Blocked by:** T5, T6, T7
- **TDD suitable:** yes
- **Plan mode:** medium (which point in the SMTP exchange separates a safe retry from `unknown`)
- **Verification:** `uv run pytest tests/test_delivery_email.py -q` passes against a local fake SMTP server.

#### T8b — WeCom channel

- [x] **Do:** Post the compact message to the WeCom group bot webhook.
- **Category:** backend — webhook transport
- **Consumes:** T5 `DeliveryChannel`, `SendResult`; T6 `render_wecom`; T7 `WECOM_WEBHOOK_URL`.
- **Produces:** `WeComChannel`, registered as `wecom`.
- **Acceptance:** Success is read from the response body, not only the HTTP status. A fake server covers acceptance, rate limiting, an invalid webhook, a malformed response, and a timeout after sending (`unknown`). A webhook URL that is not HTTPS on the WeCom host is refused. The webhook key never appears in an error or log, including `httpx` request logs. The stored destination fingerprint changes when the webhook changes.
- **Blocked by:** T5, T6, T7
- **TDD suitable:** yes
- **Plan mode:** medium (which WeCom error codes are temporary)
- **Verification:** `uv run pytest tests/test_delivery_wecom.py -q` passes.

#### T8c — WhatsApp channel

- [x] **Do:** Send the approved Twilio template, and stay **Not ready** until one is configured and its sample confirmed.
- **Category:** backend — Twilio template transport
- **Consumes:** T5 `DeliveryChannel`, `SendResult`; T6 `render_whatsapp`; T7 Twilio secrets.
- **Produces:** `WhatsAppChannel`, registered as `whatsapp`. Settings: sender, template identifier, and one destination number.
- **Acceptance:** Without a template, the channel is **Not ready**, sends nothing on schedule, and has no free-form fallback. A sandbox sender does not unlock scheduled sends. A fake server covers acceptance with a message identifier, a provider wait, permanent and authentication rejection, and a timeout after sending (`unknown`).
- **Blocked by:** T5, T6, T7
- **TDD suitable:** yes
- **Plan mode:** medium (how to recognize a sandbox sender and an unapproved template)
- **Verification:** `uv run pytest tests/test_delivery_whatsapp.py -q` passes.

#### T9 — Delivery in `scheduled-run`

- [x] **Do:** Deliver after the digest is saved, pick up pending deliveries on later checks, and reconcile interrupted `submitting` deliveries on every real locked check (even when no digest is newly generated or not due).
- **Category:** backend — CLI dispatch + exit codes
- **Consumes:** T4 `run_scheduled_check`, `CheckOutcome`; T5 `dispatch_scheduled`; the channel registry.
- **Produces:** the complete command; exit code 0 when nothing was due, every attempted channel was accepted, or the day was quiet, and non-zero when generation failed, a channel ended failed or `Unknown`, or configuration was invalid.
- **Acceptance:** One digest produces one message per confirmed channel across repeated checks. A temporary email rejection is retried by a later check without regenerating or resending to WeCom. A digest saved just before a crash is delivered by the next check on that date. No send starts after the 30-minute limit. With no active channel, the digest is still saved. A quiet later check does not erase an earlier delivery failure.
- **Blocked by:** T4, T8a, T8b
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `uv run pytest tests/test_scheduled_runner.py tests/test_scheduled_cli.py -q` passes, including spec scenarios 1 to 4 through the command with fake servers.

### Slice 3 — Local control and scheduled chat

**Exit:** a loopback client can configure a schedule, test and confirm a channel, read status, and get the setup script; a remote client, with or without a valid token, can do none of these. A saved scheduled digest can start and continue one chat.

#### T10 — Schedule API and local-only rule

- [x] **Do:** Expose schedule, channel, test, status, and script controls to local clients only.
- **Category:** mixed — API + auth + generated client
- **Consumes:** T1 `ScheduleStore`; T2 `next_due`, `apply_schedule_edit`; T3 dry-run result; T5 `readiness`, `send_test`, `confirm_test`; T7 credentials; T11 `generate_setup_script`.
- **Produces:** routes under `/api/v1/schedule` for the schedule and its next-due preview, channel settings, write-only secrets, send test, confirm test, status, records, dry run, and setup script. Status keeps last check, last delivery outcome, and a stale-check flag separate. Refusals are 403, invalid input is 400, and a missing encryption key is 409, matching existing Settings routes. The frontend client is regenerated.
- **Acceptance:**
  - Every control returns 403 to a non-loopback client even with a valid token, including one reaching the service through a local reverse proxy. Remote reads show status without destinations or secrets.
  - A missing or wrong token is still refused locally when a token is configured.
  - Another website open in the owner's browser cannot trigger a test or a change.
  - Unknown timezones, unknown sources, and invalid TLS settings are rejected. A channel cannot be enabled until it is complete and confirmed, but an incomplete one can be saved and tested.
  - Changing a destination clears confirmation and cancels pending retries via the shared `ScheduleStore` edit path. Changing the SMTP host or port without a new password is refused (following T7's SMTP environment-password authorization rules).
  - Remote mode refuses every control, whatever the client address. Confirming a test names the accepted `test_id` (also exposed as `pending_test_id` on local channel reads) and enables the channel unless the request says otherwise; a destination change turns it off. A schedule edit records already-missed dates first and persists any date still owed. Fake mode sends nothing and returns no setup script.
- **Compatibility:** existing routes keep their access rules, and CORS is unchanged.
- **Blocked by:** T3, T5, T7, T11
- **TDD suitable:** yes
- **Plan mode:** high (access boundary, including requests arriving through a local proxy)
- **Verification:** `uv run pytest tests/test_api_schedule.py tests/test_access_token.py tests/test_api_settings.py -q` passes. `npm --prefix frontend run gen:api:spec` and `npm --prefix frontend run gen:api` add only the new routes.

#### T11 — Windows setup script

- [x] **Do:** Generate an inspectable PowerShell script that registers the 15-minute task, and document setup in the README.
- **Category:** other — PowerShell setup script + docs
- **Consumes:** T3 command contract.
- **Produces:** `generate_setup_script(executable, working_directory, db_path) -> str`.
- **Acceptance:** The task runs for the current user while signed in or locked, without elevation or wake timers. It recovers missed starts, stops after 30 minutes, and sets the working directory. Running the script again does nothing when the task is identical, shows differences and asks before updating its own task, and refuses to replace an unrelated one. Paths with spaces, quotes, or `$` cannot change the command. The script contains no secret. The README covers setup, removal, and where failures appear.
- **Blocked by:** T3
- **TDD suitable:** partial
- **TDD suitable reason:** script content and quoting are testable. Registration and compare behavior are checked on Windows in T16.
- **Plan mode:** medium (how the script recognizes its own task and compares settings reliably)
- **Verification:** `uv run pytest tests/test_setup_script.py -q` passes, including a PowerShell parse of the generated script with no errors.

#### T12 — Scheduled chat and digest details

- [x] **Do:** Let the owner start or continue one chat per scheduled digest, and expose its scheduled tag and times.
- **Category:** mixed — API + history/session services + generated client
- **Consumes:** T1 `scheduled_chats` and marker; `SqliteUnitOfWork`; `SessionStore`; `resolve_session_entry`.
- **Produces:** `POST /api/v1/history/digests/{digest_id}/chat -> {session_id, created}`, with 404 for an unknown digest and 409 for one that is not scheduled; `scheduled` and `scheduled_chat_id` on history results; `scheduled_for` and `collected_at` on digest views. The frontend client is regenerated.
- **Acceptance:** The first call creates one conversation from saved evidence with original ranks and no collection. Later or simultaneous calls return the same one. Deep dive and Ask about this then work on the scheduled digest, including after a newer digest joins the conversation, while untargeted questions use the newer one. Deleting the chat offers Start chat again. CLI follow-up context never changes.
- **Compatibility:** ordinary conversations, history results, and saved digests keep their current responses apart from the new fields.
- **Blocked by:** T1
- **TDD suitable:** yes
- **Plan mode:** high (creating an already-succeeded request must satisfy existing session rules)
- **Verification:** `uv run pytest tests/test_scheduled_chat.py tests/test_api_history.py tests/test_api_sessions.py tests/test_followup_context.py -q` passes.

### Slice 4 — Frontend

**Exit:** in the browser against a local service with fake providers, the owner can configure, test, confirm, read status, start a chat, and continue it, and the screens match the prototype.

#### T13 — Schedule store

- [x] **Do:** Load and change schedule data through the generated client.
- **Category:** frontend — state + view model
- **Consumes:** T10 routes and types.
- **Produces:** `ScheduleVm`, `toScheduleVm`, `useScheduleStore`.
- **Acceptance:** Secrets are write-only and show only whether they are set. A destination edit warns that today's pending delivery will be cancelled. A remote client is read-only. Last check and last delivery outcome stay separate. Each delivery status has its own label, using "Accepted by provider". Failed saves keep the owner's input and show the reason.
- **Blocked by:** T10
- **TDD suitable:** yes
- **Plan mode:** skip
- **Verification:** `npm --prefix frontend run test -- schedule` and `npm --prefix frontend run typecheck` pass.

#### T14 — Schedule tab

- [x] **Do:** Build the Schedule tab in Settings from the prototype, without its demo controls.
- **Category:** frontend — UI state + layout
- **Consumes:** T13 store; the `SettingsDialog.vue` tab pattern.
- **Produces:** the tab and its channel cards, using these prototype anchors:
  - Schedule: `settings-tab-schedule`, `settings-schedule`, `schedule-form`, `schedule-enabled`, `schedule-time`, `schedule-timezone`, `schedule-sources`, `schedule-topic`, `schedule-juya-cap`, `schedule-next-due`, `schedule-save`
  - Status: `schedule-status`, `schedule-last-check`, `schedule-last-outcome`, `schedule-stale-warning`, `delivery-history`
  - Channels: `channel-{email,wecom,whatsapp}`, `channel-status-{ch}`, `save-channel-{ch}`, `send-test-{ch}`, `test-awaiting-{ch}`, `confirm-test-{ch}`, `resend-test-{ch}`, `channel-unreadable-{ch}`, `whatsapp-not-ready`, `destination-change-warning`
  - Setup: `schedule-setup`, `generate-setup-script`, `setup-script-copy`, `setup-script-download`, `schedule-dry-run`, `schedule-dry-run-result`
- **Acceptance:** Each channel state shows from real data: not configured, needs test, awaiting confirmation, active, off (with a **Turn on** control), **Not ready**, and unreadable. Email includes SMTP username and sender fields. Delivery history lists delivery records only (missed/quiet/failed runs appear under last outcome); stale-check warning reflects the 45-minute threshold. The next due time appears before saving, along with the note on live source settings and the 20-story cap. Send test says it sends a fixed sample. The remote view hides sources, topic, and destination values and disables inputs. The dialog works by keyboard and at 400 px, and announces status changes.
- **Blocked by:** T13
- **TDD suitable:** partial
- **TDD suitable reason:** states, gating, and payloads are testable. Layout, theme, and motion are compared with the prototype.
- **Plan mode:** medium (which prototype states exist only as demo data)
- **Verification:** `npm --prefix frontend run test -- settings schedule channel` passes; browser comparison with the prototype at 1280 and 400 px in light and dark themes.

#### T15 — Scheduled digests in history and chat

- [x] **Do:** Tag scheduled results, open their chat, and show which digest each kind of question uses.
- **Category:** frontend — history/thread UI + state
- **Consumes:** T12 route and fields.
- **Produces:** the history and thread flow, using prototype anchors `history-scheduled-tag`, `history-start-chat`, `history-continue-chat`, `digest-scheduled-meta`, `scheduled-digest-highlight`, and `latest-context-notice`.
- **Acceptance:** **Start chat** becomes **Continue chat** once a chat exists. Continuing scrolls to and highlights the original digest, without motion when reduced motion is on. When the conversation holds a newer digest, a notice names the one untargeted questions use, while entry buttons still target the scheduled digest. If the chat was deleted elsewhere, the panel recovers and offers **Start chat**. The header shows scheduled and collection times separately when they differ.
- **Blocked by:** T12
- **TDD suitable:** partial
- **TDD suitable reason:** button states, targets, and recovery are testable. The highlight's look is compared with the prototype.
- **Plan mode:** skip
- **Verification:** `npm --prefix frontend run test -- history thread` and `npm --prefix frontend run typecheck` pass; browser comparison with the prototype.

### Slice 5 — Live verification

**Exit:** a real scheduled task delivers a real digest to the owner's own destinations, and the results are recorded in the spec.

#### T16 — Windows and provider verification

- [ ] **Do:** Run the generated script on the owner's PC and send real messages to the owner's own accounts, with the owner's go-ahead for each provider.
- **Category:** other — live manual verification
- **Consumes:** the integrated app.
- **Produces:** results recorded under the spec's "To verify before live release", and measured WeCom and Twilio limits applied to T6's settings.
- **Acceptance:** The task runs while locked, catches up after sleep, stops a hung run at 30 minutes, and loads the same `.env` and `.key` as the service. Running the script again behaves as in T11. Real email and WeCom messages are accepted with working links. WhatsApp stays **Not ready** unless a template is approved. No secret appears in logs or the task definition.
- **Blocked by:** T8c, T9, T14, T15
- **TDD suitable:** no
- **TDD suitable reason:** real Windows scheduling and provider acceptance cannot be automated here. The checklist covers them.
- **Plan mode:** skip
- **Verification:** manual checklist of spec scenarios 4 to 7, 15, 18, 21, and 22, with each result recorded; `uv run pytest -q` and `npm --prefix frontend run test` pass.

## Plan changelog

| Date | Change | Kind |
|------|--------|------|
| 2026-12-20 | Initial plan | — |
| 2026-12-21 | Reformatted for the updated writing-plans skill: file map by task, shared constraints stated once, duplicated workflow and TDD sections removed | Equivalent |
| 2026-12-21 | Split T8 into T8a (email), T8b (WeCom), and T8c (WhatsApp). T9 no longer waits for WhatsApp (agreed) | Material |
| 2026-12-21 | Corrected dependencies: T5 on T1 and T2; T6 on T1; T9 on T4, T8a, and T8b; T10 on T3, T5, T7, and T11; T12 on T1; T15 on T12; T16 on T8c, T9, T14, and T15. T12 now owns the chat route (agreed) | Material |
| 2026-12-21 | A missing or unreadable LLM does not use a generation attempt (agreed; the spec is silent) | Material |
| 2026-12-21 | Assigned code findings to tasks: atomic scheduled marker (T1), upgrade-free dry run (T3), failure classification, Juya selection cap, and hard time limit (T4), `submitting` recovery (T5), local-proxy and cross-site refusal (T10), working directory (T11) (agreed) | Material |
| 2026-12-21 | Settled `filelock`, `tzdata`, standard-library SMTP, and per-channel settings storage. Removed the reference to a nonexistent T17 | Equivalent |
| 2026-12-26 | Located T3 dry-run result in `scheduling/preview.py` so T10 reuses the same read-only check without importing the CLI | Equivalent |
| 2026-12-26 | T4 extends the Juya confirmation gate for enforced caps (`source_settings.py`), preserves sanitized connector failure identity across crash recovery (`graph/state.py`, `graph/nodes/collect.py`), and supervises scheduled work across a process boundary | Material |
| 2026-12-26 | T5 enforces destination-change cancellation in `ScheduleStore` shared by local edits; T9 reconciles interrupted submissions on every real locked check | Material |
| 2026-12-26 | Clarified T7/T10 SMTP environment authorization: bind on first local setup only, re-enter on host or port changes, never inherit a deleted override's authorization | Material |
| 2026-12-27 | T12 file map adds the history query, the unit of work schedule store, and the session router that builds digest views; the regenerate row lists `frontend/openapi.json` | Equivalent |
| 2026-12-27 | T10 refuses all schedule controls in remote mode (a header-less local proxy cannot be detected), enables a channel on confirmation, turns it off on a destination change, persists an owed date on schedule edits, and keeps fake mode from sending or issuing a setup script | Material |
| 2026-12-27 | T10 confirmation names the accepted test it confirms (`test_id`, with `pending_test_id` on local channel reads), so one tab cannot confirm another tab's destination; T5 binds a channel with no saved destination when its test is accepted, so an environment WeCom webhook can be confirmed; schedule edits record already-missed dates first. T13/T14 send `test_id` | Material |
| 2026-12-28 | T14 adds SMTP username and sender fields and a Turn on control for an off channel; delivery history lists delivery records only (missed/quiet appear under last outcome); stale copy says 45 minutes; remote view omits sources, topic, and destinations; file map adds `stores/settings.ts`, `AppIcon.vue`, and `settings-dialog.test.ts` | Material |
| 2026-12-28 | T15 file map adds `App.vue`, `Composer.vue`, `thread/format.ts`, `styles/history.css`, `i18n/labels.ts`, and their tests; review fixes bind a shown destination to its pending test, clear write-only drafts, and move the context notice into the composer dock | Equivalent |
| 2026-12-28 | Browser QA polish: scheduled digest views carry `schedule_timezone` and sessions carry `scheduled_digest_id` (two additive API fields, client regenerated); schedule times, including channel test times, show in the schedule's zone; the latest-context notice survives a reload; Thread keeps the latest in view as the dock grows and shows the digest header on focus; Settings shows the composer source order and logos, "Changes apply from the next future time" help, "Times are in {zone}", `N of 3` attempts, humanized delivery errors, and resets tab scroll | Material |
