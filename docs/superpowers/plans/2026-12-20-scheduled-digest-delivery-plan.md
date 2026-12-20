# Implementation plan: Local scheduled digest delivery

**Spec:** [docs/superpowers/specs/2026-12-06-scheduled-digest-delivery-design.md](../specs/2026-12-06-scheduled-digest-delivery-design.md)
**ADR:** [docs/adr/0017-local-scheduled-digest-delivery.md](../../adr/0017-local-scheduled-digest-delivery.md) (also relies on ADR-0013, ADR-0014, ADR-0015)
**Prototype:** OpenDesign project "AI News Research Agent", file `research-chat-prototype.html` (Schedule tab, History scheduled tag, scheduled chat). Anchors are listed in the frontend tasks. Do not use `-v1` or `-v2`.
**Created:** 2026-12-20
**Goal scope:** One goal: a local, Windows-only scheduled digest. A Task Scheduler check runs `ai-news-agent scheduled-run` every 15 minutes, which generates at most one digest per local date and delivers it to email, WeCom, and gated WhatsApp, with Settings and an on-demand chat. Hosting is out of scope.

## Summary

Ships a `scheduled-run` CLI command, schedule and delivery storage (schema 5 to 6), three delivery channels with their renderers, local-only Settings routes, a generated PowerShell setup script, a "Scheduled digest" Settings tab, and Start chat / Continue chat for saved scheduled digests.

Out of scope: any hosted deployment or Postgres move, cron/launchd, wake timers, pre-sign-in execution, manual resend of an `Unknown` send, multiple destinations per channel, failure notifications over a channel, a public share page, message mockups beyond what the renderers need. Live provider checks (Twilio template approval, WeCom byte cap) are verification at the end, not part of the automated suite.

## Discovery notes

- Reuse: `run_digest(request, connectors=, model=, store=, now_provider=, session_id=None)` in `graph/workflow.py` has no FastAPI or session dependency. `cli.py::_run_digest_command` already composes `DigestStore`, `SourceSettingsService`, `CredentialsProvider`, `build_connectors`, `build_chat_model`, then handles `unreadable` and `unset` LLM states. `scheduled-run` reuses that composition (extract a shared helper rather than copy it).
- Reuse: `CredentialsProvider(db_path, key_file=key_file_path_for(db_path))` with `_ALL_KNOWN_NAMES`, Fernet storage, `unreadable` status, and `credential_health.py`. The four new secrets extend the known-name set.
- Reuse: `OwnerAccessMiddleware` loopback-write rule for `/settings/credentials`. `SessionStore.create_session`, `session_messages`, and `session_requests` are what Start chat seeds.
- Reuse: `DigestStore` migration pattern (`SCHEMA_VERSION = "5"`, `_apply_vN_ddl`, backup then transactional upgrade in `init_schema`). Schema 6 follows it. `frontend` has `npm run gen:api:spec` and `gen:api` to regenerate the client.
- Constraint (finding): the CLI's "latest digest" reads `runs.session_id IS NULL` in `_latest_digest_row` and `_latest_run_id`. A scheduled run has no session, so it would silently become Shared-interface context. The scheduled marker must exclude these runs from both queries (spec: "never replace CLI context").
- Constraint (finding): `resolve_session_entry` allows a targeted follow-up only when the digest's run id appears in the session's `session_requests`. Start chat must seed a succeeded request carrying the scheduled run id; `runs.session_id` stays NULL.
- Constraint (finding): `OwnerAccessMiddleware` applies the loopback rule only when no token is configured, and only to `/settings/credentials`. Delivery routes must be loopback-only for writes and tests even when a token is set (spec: "loopback plus owner token").
- Constraint: no scheduler, SMTP, file-lock, or time-zone-data dependency exists (`tzdata` is absent, and Windows has no system zone database for `zoneinfo`). New dependencies: `tzdata` (Windows), an SMTP approach (stdlib `smtplib` in a worker thread vs a library), and a lock approach (stdlib `msvcrt` vs `filelock`). Twilio and WeCom use the existing `httpx`, with no Twilio SDK.
- Constraint: `llm.py` guarded clients wait up to 600 s per operation, so the 30-minute invocation limit must be enforced around the whole run, not per call.
- Constraint: `cli.py` defaults the database to the current directory. `scheduled-run` requires an absolute, existing `--db-path`.
- Patterns to follow: flat modules plus packages (`connectors/`, `tools/`, `services/`); SQLite via `DigestStore._conn`; Pydantic DTOs under `api/schemas/`; routers under `api/routers/`; pytest under `tests/` (`test_<area>.py`); Vue stores/vm/components with vitest.
- Anti-goals: no drive-by refactors of `cli.py`, `digest_store.py`, or the settings router beyond the extraction and additions named here. No Postgres/ORM work. No change to interactive digest or follow-up behavior.

## File map

### Goal: Schedule, storage, and run engine

| Path | Create/Modify | Responsibility | Public surface | Verified/Provisional |
|------|---------------|----------------|----------------|---------------------|
| `src/ai_news_agent/repositories/digest_store.py` | modify | Schema 5 to 6: `digest_schedule`, `scheduled_runs`, `delivery_records`, `scheduled_chats`; scheduled marker on `runs`; exclude scheduled runs from the two CLI latest-context queries | `SCHEMA_VERSION = "6"`, `_apply_v6_ddl` | verified path; DDL provisional |
| `src/ai_news_agent/scheduling/__init__.py` | create | Package marker | none | provisional |
| `src/ai_news_agent/scheduling/models.py` | create | Schedule, run, record dataclasses/enums | `DigestSchedule`, `ScheduledRun`, `DeliveryRecord`, `DeliveryStatus` | provisional |
| `src/ai_news_agent/scheduling/store.py` | create | Schedule/run/record persistence over `DigestStore` | `ScheduleStore` | provisional |
| `src/ai_news_agent/scheduling/timing.py` | create | Due rule, next-due, DST resolution, same-date catch-up, midnight cutoff | `effective_due_instant`, `is_due`, `next_due`, `scheduled_date_for` | provisional |
| `src/ai_news_agent/scheduling/lock.py` | create | OS file lock held for an invocation | `acquire_run_lock` | provisional |
| `src/ai_news_agent/scheduling/request.py` | create | Build the scheduled `DigestRequest` (schedule sources/topic, live profiles, Juya stories, All capped at 20) | `build_scheduled_request` | provisional |
| `src/ai_news_agent/scheduling/runner.py` | create | One invocation: due check, generation budget, 30-minute limit, quiet-day and partial rules, hand-off to delivery | `run_scheduled_check`, `CheckOutcome` | provisional |
| `src/ai_news_agent/cli.py` | modify | `scheduled-run` parser/handler, `--db-path` required absolute, `--dry-run`, exit codes; shared composition helper extracted from `_run_digest_command` | `scheduled-run` | verified |
| `pyproject.toml` | modify | `tzdata` on Windows; SMTP/lock dependencies if chosen | dependencies | verified |
| `tests/test_scheduled_timing.py`, `tests/test_scheduled_lock.py`, `tests/test_scheduled_store.py`, `tests/test_scheduled_runner.py`, `tests/test_scheduled_cli.py`, `tests/test_digest_store_schema6.py` | create | Engine acceptance | pytest | provisional |

### Goal: Delivery channels

| Path | Create/Modify | Responsibility | Public surface | Verified/Provisional |
|------|---------------|----------------|----------------|---------------------|
| `src/ai_news_agent/delivery/__init__.py` | create | Package marker | none | provisional |
| `src/ai_news_agent/delivery/channel.py` | create | Channel protocol and result type | `DeliveryChannel`, `SendResult` (accepted / retryable / permanent / unknown) | provisional |
| `src/ai_news_agent/delivery/render.py` | create | Per-channel renderers: email HTML + text, WeCom byte-bounded Markdown, WhatsApp template variables; one-headline-per-source selection; escaping; omission counts | `render_email`, `render_wecom`, `render_whatsapp` | provisional |
| `src/ai_news_agent/delivery/email.py` | create | SMTP over verified TLS; result classification | `EmailChannel` | provisional |
| `src/ai_news_agent/delivery/wecom.py` | create | Webhook post; result classification | `WeComChannel` | provisional |
| `src/ai_news_agent/delivery/whatsapp.py` | create | Twilio send via `httpx`; readiness check | `WhatsAppChannel` | provisional |
| `src/ai_news_agent/delivery/dispatch.py` | create | Idempotent scheduled dispatch: records, retry spacing, `Unknown` rule, destination-change cancellation, confirmation gate | `dispatch_scheduled`, `send_test` | provisional |
| `src/ai_news_agent/credentials.py` | modify | Extend known names with `SMTP_PASSWORD`, `WECOM_WEBHOOK_URL`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`; delivery names do not go to the LLM or source flows | `DELIVERY_CREDENTIAL_NAMES` | verified |
| `src/ai_news_agent/credential_health.py` | modify | Auth rejection flags health; timeouts do not | `credential_name_to_source` mapping for delivery names | verified |
| `tests/test_delivery_render.py`, `tests/test_delivery_channels.py`, `tests/test_delivery_dispatch.py`, `tests/test_delivery_credentials.py` | create | Delivery acceptance with fake SMTP and fake HTTP servers | pytest | provisional |

### Goal: API, setup script, and scheduled chat

| Path | Create/Modify | Responsibility | Public surface | Verified/Provisional |
|------|---------------|----------------|----------------|---------------------|
| `src/ai_news_agent/api/auth.py` | modify | Loopback-only for delivery write, test, and script routes even when a token is set | `OwnerAccessMiddleware` | verified |
| `src/ai_news_agent/api/schemas/schedule.py` | create | Schedule, channel, record, status DTOs (redacted for remote) | Pydantic models | provisional |
| `src/ai_news_agent/api/routers/schedule.py` | create | `/api/v1/schedule` routes: get/put schedule, channel config, send test, confirm test, status, records, setup script, dry run | router | provisional |
| `src/ai_news_agent/api/app.py` | modify | Mount the router | `create_app` | verified |
| `src/ai_news_agent/api/deps.py` | modify | Dependency for `ScheduleStore` | `get_schedule_store` | verified |
| `src/ai_news_agent/scheduling/setup_script.py` | create | Generate the PowerShell script (compare/confirm, no secrets, no elevation, no wake) | `generate_setup_script` | provisional |
| `src/ai_news_agent/services/scheduled_chat.py` | create | Start chat / Continue chat: seed one session per scheduled digest, resolve existing one | `start_or_get_scheduled_chat` | provisional |
| `src/ai_news_agent/api/routers/history.py`, `src/ai_news_agent/api/schemas/history.py` | modify | Scheduled tag and chat link on history results | `scheduled: bool`, `scheduled_chat_id` | verified |
| `src/ai_news_agent/services/digest_views.py`, `src/ai_news_agent/api/schemas/digests.py` | modify | Scheduled date and collection time on a digest view | `scheduled_for`, `collected_at` | verified |
| `README.md`, `docs/` | modify | Windows setup section | docs | verified |
| `tests/test_api_schedule.py`, `tests/test_setup_script.py`, `tests/test_scheduled_chat.py` | create | API, script, and chat acceptance | pytest | provisional |

### Goal: Frontend (Schedule tab, history, thread)

| Path | Create/Modify | Responsibility | Public surface | Verified/Provisional |
|------|---------------|----------------|----------------|---------------------|
| `frontend/src/api/generated/*` | regenerate | Client from the new OpenAPI | generated | verified |
| `frontend/src/vm/schedule.ts` | create | Schedule view model and mappers | `ScheduleVm`, `toScheduleVm` | provisional |
| `frontend/src/stores/schedule.ts` | create | Load/save schedule, channels, tests, records, script | `useScheduleStore` | provisional |
| `frontend/src/components/settings/SchedulePanel.vue` | create | Schedule card, status strip, setup, history table | component | provisional |
| `frontend/src/components/settings/ChannelCard.vue` | create | One channel card and its states | component | provisional |
| `frontend/src/components/settings/SettingsDialog.vue` | modify | Add the Schedule tab | existing | verified |
| `frontend/src/components/history/HistoryPanel.vue`, `frontend/src/stores/history.ts`, `frontend/src/vm/history.ts` | modify | Scheduled tag, Start/Continue chat | existing | verified |
| `frontend/src/components/thread/DigestReply.vue`, `Thread.vue`, `frontend/src/stores/thread.ts` | modify | Scheduled date/collection time, highlight, latest-context notice | existing | verified |
| `frontend/src/styles/settings.css` (and `thread.css` for the highlight) | modify | Rules copied from the prototype | CSS | verified |
| `frontend/src/**/schedule*.test.ts`, history and thread tests | create/modify | Component and store tests | vitest | provisional |

### Blast radius

| Path | Why sensitive | Behavior that must stay intact |
|------|----------------|-------------------------------|
| `repositories/digest_store.py` | Migration and core queries | Schema 5 databases upgrade with backup and no data loss; interactive and CLI latest-context results unchanged for non-scheduled runs |
| `cli.py` (`_run_digest_command`) | Extraction for shared composition | `digest` flags, exit codes, and messages unchanged |
| `credentials.py`, `credential_health.py` | Secret handling | Existing names, `unreadable` rule, no env fallback for an unreadable override, existing credential tests |
| `api/auth.py` | Owner access boundary (ADR-0014) | Token rules unchanged; credential-write loopback rule unchanged; new rule adds, never relaxes |
| `api/routers/history.py` and history search | `dN:rN` references | Tokens and search results for existing digests unchanged |
| `pyproject.toml` | New dependencies | Existing install and test commands still work |

## Workflow (for implementers)

1. **writing-plans** produced this file (type-1 decomposition).
2. Per subtask: **Plan mode** + **planning-subtasks** → type-2 plan in the session plan file, approved with **ExitPlanMode**, when **Plan mode** is `high` (or `medium` with a real remaining unknown).
3. **Implementation** (after plan approval): **test-driven-development** when **`TDD suitable: yes`** (or the TDD slice of **`partial`**); follow **Verification** when **`no`**.
4. Equivalent internal changes: record and continue. A subtask split or merge updates the subtasks and logs a row. Material changes: pause and confirm, then log a **Plan changelog** row.

## Subtasks

Dependency notation: `Blocked by: T1` means start after T1 is done. Order is backend-first because the recovery rules (Unknown, idempotency, catch-up) constrain what the UI can promise. The prototype fixes the UI.

### Slice 1 — Scheduled run engine

**Exit:** against a temporary database with fake connectors and the fake LLM, `ai-news-agent scheduled-run --db-path <abs>` run repeatedly across a simulated day generates and persists exactly one scheduled digest, honors the lock, catch-up, midnight, and two-attempt rules, never alters the CLI's manual follow-up context, and `--dry-run` changes nothing. No delivery yet.

#### T1 — Schema 6 and scheduled marker

- [ ] **Do:** Add schema 6 tables and the scheduled marker on runs, with a backed-up transactional upgrade from 5, and exclude scheduled runs from the CLI latest-context queries.
- **Consumes:** `DigestStore.init_schema`, `_apply_v5_ddl` pattern, `_latest_digest_row`, `_latest_run_id`.
- **Produces:** `SCHEMA_VERSION = "6"`; tables `digest_schedule` (single row), `scheduled_runs` (PK scheduled local date; status, generation attempt count, run id, collection time, scheduled-for instant), `delivery_records`, `scheduled_chats` (run id to session id); `runs` scheduled marker; `ScheduleStore` CRUD in `scheduling/store.py` and the models in `scheduling/models.py`.
- **Acceptance:** A schema-5 database upgrades to 6 with data intact, a backup, and rollback on failure; a fresh database creates schema 6. A scheduled run never appears in `get_latest_digest`, `get_latest_followup_context`, or `_latest_run_id`; a manual digest still does. Scheduled digests still appear in history search and `dN:rN` references. Fake mode (`fake_runtime_db`) still copies and upgrades.
- **Compatibility:** Interactive session digests and manual CLI digests behave exactly as before.
- **Blocked by:** —
- **Plan mode:** high (migration plus a shared query on core data)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_digest_store_schema6.py tests/test_scheduled_store.py -q`; then the full `uv run pytest -q`.

#### T2 — Timing rules

- [ ] **Do:** Implement the pure due-time logic: effective due instant per local date in the saved IANA timezone, next future due time, same-date catch-up, midnight cutoff for starting, and edit rules.
- **Consumes:** `DigestSchedule` and `ScheduledRun` models from T1.
- **Produces:** `effective_due_instant(schedule, local_date)`, `is_due(schedule, runs, now)`, `next_due(schedule, now)`, `scheduled_date_for(...)`, `can_start(...)`; `tzdata` declared for Windows.
- **Acceptance:** Spring-forward gap resolves to the first valid instant after the gap; fall-back repeat uses the first occurrence; never two runs for one local date. Enabling, changing time, or changing timezone sets the next future due time, so an already-past time today is not due and an already-processed date is not repeated. A date with no check before midnight becomes missed and is not started the next day. A start before midnight stays on the original scheduled date. Saved timezone wins over the OS timezone.
- **Blocked by:** T1
- **Plan mode:** medium (named unknown: how the edit baseline is stored so a catch-up owed before the edit is not lost)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_scheduled_timing.py -q`

#### T3 — Run lock and `scheduled-run` command shell

- [ ] **Do:** Add the OS file lock and the `scheduled-run` command: required absolute existing `--db-path`, `--dry-run`, exit codes, `last_checked_at` updates, and logging. The command exits cleanly when nothing is due.
- **Consumes:** T1 store, T2 `is_due`; `cli.py` parser pattern.
- **Produces:** `acquire_run_lock(path)` (nonblocking, released on process death); `ai-news-agent scheduled-run`; `last_checked_at` written on every non-dry-run check; dry-run result text ("Due: no. Next digest ...").
- **Acceptance:** A second concurrent invocation exits 0 with no work. A killed process releases the lock. A relative or missing `--db-path` exits non-zero with a clear message. `--dry-run` takes no lock, writes nothing (not even `last_checked_at`), collects nothing, and states whether a run is due. Not due or disabled exits 0. No `--force` flag exists.
- **Compatibility:** `digest`, `history-*`, `service`, and `demo-db` commands unchanged.
- **Blocked by:** T1, T2
- **Plan mode:** medium (named unknown: stdlib `msvcrt` locking vs the `filelock` dependency, and testing process-death release on Windows)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_scheduled_lock.py tests/test_scheduled_cli.py -q`

#### T4 — Scheduled generation

- [ ] **Do:** Implement `run_scheduled_check`: build the scheduled request, run the pipeline with the shared composition, persist, and enforce the generation budget and 30-minute limit.
- **Consumes:** T3 shell and lock; `run_digest`; the composition helper extracted from `_run_digest_command`; `SourceSettingsService` live profiles and language.
- **Produces:** `build_scheduled_request` (schedule sources and topic; live item counts and language; Juya stories mode; Juya All capped at 20 with the omitted count recorded); `CheckOutcome`; scheduled-run records with the scheduled date and collection time; the run marked scheduled.
- **Acceptance:** Two generation attempts per date at most for transient failure (timeout, crash, or all sources unavailable); a third check does not collect. A usable digest is persisted before any delivery step and never regenerated. All sources succeed with no matches ends the day with "No eligible results" and no second attempt; some sources failed with the rest empty counts as transient, not empty. Partial results are persisted and name the failed sources. An invocation over 30 minutes is stopped, recorded failed, and the lock released. An unreadable or missing LLM records a failure with that reason and sends nothing. Changing the global Juya count or output language changes the next scheduled digest without editing the schedule. A run started at 23:50 finishes under its original scheduled date.
- **Compatibility:** `run_digest` and interactive digests unchanged.
- **Blocked by:** T3
- **Plan mode:** high (extraction from `cli.py`, timeout cancellation, Juya cap mapping)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_scheduled_runner.py -q`; `uv run ai-news-agent scheduled-run --db-path <abs temp db> --dry-run` against a fake-mode database.

### Slice 2 — Delivery

**Exit:** with the engine from Slice 1 and fake SMTP, WeCom, and Twilio servers, one scheduled date delivers once per confirmed channel, retries only definite temporary rejections on the agreed spacing, stops on `Unknown`, cancels on a destination change, and never exposes a secret.

#### T5 — Channel interface, records, and retry policy

- [ ] **Do:** Define the channel result contract and implement idempotent dispatch over delivery records, with retry spacing, `Unknown`, destination-change cancellation, the confirmation gate, and test records.
- **Consumes:** T1 `delivery_records`; T4 persisted scheduled run and digest.
- **Produces:** `DeliveryChannel`, `SendResult` (accepted with message id, retryable rejection with optional wait, permanent failure, unknown); `dispatch_scheduled(...)`, `send_test(...)`.
- **Acceptance:** A scheduled `(date, channel)` is accepted at most once; duplicate checks, retries, and catch-ups never resend. Three attempts per channel, with a minimum 15 then 60 minutes between attempts, extended by a provider wait, none after the scheduled date ends. A timeout or crash after submission records `Unknown` with no automatic retry and no resend path. A destination change cancels the pending retry for both destinations and resets confirmation; the destination is rechecked immediately before each retry submission. An unconfirmed or changed destination is skipped for scheduled sends. A test is its own record, uses a fixed sample, is never retried, and does not consume the scheduled slot. One failing channel does not block another.
- **Blocked by:** T4
- **Plan mode:** high (recovery rules; exact crash points)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_delivery_dispatch.py -q`

#### T6 — Renderers

- [ ] **Do:** Render a digest for each channel with escaping and bounded size.
- **Consumes:** T4 digest; `rendering.py` for existing formatting where reusable.
- **Produces:** `render_email` (HTML + plain text), `render_wecom` (UTF-8 byte-bounded Markdown), `render_whatsapp` (template variables), headline selection (one per source first, original display ranks preserved), omission counts.
- **Acceptance:** WeCom output never exceeds the byte cap (counted in bytes, Chinese text included), contains whole items only, keeps source links, and states how many saved entries it omitted, separately from entries omitted at generation by the Juya cap. HTML and Markdown control characters in source content appear as literal text in email and WeCom. Selection with a three-headline budget over Juya, GitHub, and Hugging Face entries takes one per source. Mixed-section order and ranks match the digest.
- **Blocked by:** T4
- **Plan mode:** medium (named unknown: exact WeCom byte cap and Twilio variable limits; build to a configurable constant and confirm in T17)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_delivery_render.py -q`

#### T7 — Delivery credentials and health

- [ ] **Do:** Extend credential storage with the four delivery secrets and map provider outcomes to credential health.
- **Consumes:** `CredentialsProvider`, `CREDENTIAL_ENV_NAMES` pattern, `credential_health.py`.
- **Produces:** `SMTP_PASSWORD`, `WECOM_WEBHOOK_URL`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` as known names; a clean separation from `CREDENTIAL_ENV_NAMES` source flows; `unreadable` blocks only that channel; an explicit provider authentication rejection flags health while a timeout does not.
- **Acceptance:** Delivery names are accepted by the provider and rejected elsewhere as before. An unreadable saved secret blocks its channel and never falls back to the environment. No secret value appears in any provider output, log line, record, or error. SMTP host or port changes require re-entering the password before the saved value is used with the new server.
- **Compatibility:** Existing credential names, ordering, and tests unchanged.
- **Blocked by:** T1
- **Plan mode:** medium (named unknown: where non-secret channel fields live, `digest_schedule` JSON vs per-channel columns)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_delivery_credentials.py tests/test_credentials.py -q`

#### T8 — Channel transports

- [ ] **Do:** Implement the email, WeCom, and WhatsApp channels and classify provider outcomes.
- **Consumes:** T5 contract, T6 renderers, T7 credentials.
- **Produces:** `EmailChannel` (implicit TLS or mandatory STARTTLS with certificate verification; never plaintext), `WeComChannel`, `WhatsAppChannel` (approved production template only; Not ready otherwise; no free-form fallback; sandbox does not unlock scheduled sends).
- **Acceptance:** Fake servers cover accept, temporary rejection (including a provider wait), permanent rejection, authentication rejection, timeout and dropped connection after submission (`Unknown`), and invalid certificate. Plaintext SMTP configuration is rejected. WhatsApp without a configured approved template is Not ready and skipped. Redaction removes recipient detail, credentials, and webhook keys from stored errors.
- **Blocked by:** T5, T6, T7
- **Plan mode:** high (SMTP library choice, TLS verification, and result classification per provider)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_delivery_channels.py -q`

#### T9 — Wire delivery into `scheduled-run`

- [ ] **Do:** After persistence, dispatch to every confirmed channel inside the same invocation and fold outcomes into the exit code and status.
- **Consumes:** T4 runner, T5 dispatch, T8 channels.
- **Produces:** end-to-end scheduled delivery; "last delivery outcome" stored separately from `last_checked_at`; exit code 0 when nothing was due, all attempted channels were accepted, or the day ended with No eligible results; non-zero when generation failed or a channel ended failed or `Unknown`.
- **Acceptance:** Acceptance scenarios 1 to 5 and 7 of the spec on fake servers: one digest and one message per channel across repeated checks; a temporary SMTP rejection retries on the later check without regenerating or resending to WeCom; overlapping invocations send once; a timeout leaves `Unknown`.
- **Blocked by:** T8
- **Plan mode:** skip (wiring against the two completed contracts)
- **TDD suitable:** partial
- **TDD suitable reason:** the exit-code and status folding are testable; the wiring itself is verified by the integration run.
- **Verification:** `uv run pytest tests/test_scheduled_runner.py tests/test_delivery_dispatch.py -q`; `uv run ai-news-agent scheduled-run --db-path <abs temp db>` against fake servers.

### Slice 3 — Local control surface

**Exit:** from a loopback client the schedule can be configured, a channel tested and confirmed, status and records read, and the setup script generated. A non-loopback client cannot do any of that, with or without a token. A saved scheduled digest can start and continue one chat.

#### T10 — Loopback guard and schedule API

- [ ] **Do:** Add the `/api/v1/schedule` routes and the loopback-only rule for delivery writes.
- **Consumes:** `OwnerAccessMiddleware`, `ScheduleStore`, T5 `send_test`, `CredentialsProvider`.
- **Produces:** routes for schedule get/put (with next-due preview), per-channel config, secrets (write-only), send test, confirm test, status (last check, last delivery outcome, stale flag), records, and setup script; redacted read-only status for remote callers; OpenAPI entries and a regenerated frontend client.
- **Acceptance:** Writes, tests, confirmations, secrets, dry run, and script generation return 403 for a non-loopback client even with a valid token; remote reads return redacted status (no destination or secret values). Validation rejects an unknown timezone, an unknown source, invalid TLS settings, and enabling a channel without confirmation, while saving an incomplete channel for testing is allowed. A destination change resets confirmation. Changing the SMTP host or port without a new password is refused. No secret value appears in any response.
- **Compatibility:** Existing route auth, `/settings/credentials` loopback rule, and CORS unchanged.
- **Blocked by:** T9
- **Plan mode:** high (boundary change in `auth.py`; DTO redaction)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_api_schedule.py -q`; `npm --prefix frontend run gen:api:spec` then `npm --prefix frontend run gen:api` (no diff other than the additions).

#### T11 — Windows setup script

- [ ] **Do:** Generate an inspectable PowerShell script and document the Windows setup.
- **Consumes:** T3 command contract; resolved executable and absolute database path.
- **Produces:** `generate_setup_script(...)`; the route's script text; a README section.
- **Acceptance:** The script registers a 15-minute repeating task for the current user, without elevation, only while signed in, with no wake timers and missed-start recovery enabled, running `scheduled-run --db-path <abs>`. It contains no secret and no credential argument. Re-running does nothing when identical, shows differences and asks for confirmation for a recognized task, and refuses to overwrite an unrelated task. Generated only on a loopback client.
- **Blocked by:** T3
- **Plan mode:** medium (named unknown: reliably identifying "our" task, for example a description marker, and the `Register-ScheduledTask` flags)
- **TDD suitable:** partial
- **TDD suitable reason:** script text and quoting are testable; actual Task Scheduler behavior is verified on the machine in T17.
- **Verification:** `uv run pytest tests/test_setup_script.py -q`; `powershell -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile(...)"` syntax parse of the generated script.

#### T12 — Scheduled chat and digest metadata

- [ ] **Do:** Add the scheduled tag and chat association: Start chat seeds one dedicated session from the saved digest, Continue chat reopens it, and digest views carry the scheduled date and collection time.
- **Consumes:** T1 `scheduled_chats`; `SessionStore.create_session`; `session_messages` and `session_requests`; `resolve_session_entry`; history and digest view schemas.
- **Produces:** `start_or_get_scheduled_chat(run_id)`; `scheduled` and `scheduled_chat_id` on history results; `scheduled_for` and `collected_at` on digest views; the data the "latest digest in this chat" notice needs.
- **Acceptance:** Start chat creates exactly one session per scheduled digest, collects nothing, and keeps original ranks and evidence; a targeted deep dive or ask on the scheduled digest then works. A repeat call returns the same session. Deleting the session offers Start chat again and leaves the digest in history. The scheduled digest never becomes the CLI's manual follow-up context, with or without a chat. When the session later holds a newer digest, untargeted follow-ups still use that newer digest and the scheduled digest stays targetable (ADR-0015).
- **Compatibility:** Session, message, and request semantics for ordinary conversations; `dN:rN` tokens and history search.
- **Blocked by:** T1, T4
- **Plan mode:** high (seeding a succeeded request is an unverified integration with the session request invariants)
- **TDD suitable:** yes
- **Verification:** `uv run pytest tests/test_scheduled_chat.py tests/test_api_sessions.py tests/test_followup_context.py -q`

### Slice 4 — Frontend

**Exit:** in the browser against the local service (fake mode), the Schedule tab, history scheduled flow, and scheduled thread match the OpenDesign prototype, and the integrated flow works end to end: configure, test, confirm, see status and records, Start chat, Continue chat.

#### T13 — Schedule store and view model

- [ ] **Do:** Add the schedule view model and store over the regenerated client.
- **Consumes:** T10 routes and generated types.
- **Produces:** `ScheduleVm`, `toScheduleVm`, `useScheduleStore` (load, save with next-due preview, channel save, secret write, test, confirm, script generation, dry run), a remote read-only flag, a stale-check flag.
- **Acceptance:** Payloads match the API; a destination edit surfaces the cancel-today warning; secrets are write-only (configured or not configured only); remote mode disables all writes; last check and last delivery outcome stay separate; every delivery status maps to a distinct label ("Accepted by provider", never "Delivered").
- **Blocked by:** T10
- **Plan mode:** skip
- **TDD suitable:** yes
- **Verification:** `npm --prefix frontend run test -- schedule`

#### T14 — Settings Schedule tab

- [ ] **Do:** Build the Schedule tab from the prototype: schedule card, status strip, channel cards in every state, Windows setup panel, delivery history, remote read-only view.
- **Consumes:** T13 store; `SettingsDialog.vue` tab pattern; prototype anchors `settings-tab-schedule`, `settings-schedule`, `schedule-form`, `schedule-enabled`, `schedule-time`, `schedule-timezone`, `schedule-sources`, `schedule-topic`, `schedule-juya-cap`, `schedule-next-due`, `schedule-save`, `schedule-status`, `schedule-last-check`, `schedule-last-outcome`, `schedule-stale-warning`, `channel-{email,wecom,whatsapp}`, `channel-status-{ch}`, `send-test-{ch}`, `confirm-test-{ch}`, `resend-test-{ch}`, `test-awaiting-{ch}`, `save-channel-{ch}`, `whatsapp-not-ready`, `channel-unreadable-{ch}`, `destination-change-warning`, `schedule-setup`, `generate-setup-script`, `setup-script-copy`, `setup-script-download`, `schedule-dry-run`, `schedule-dry-run-result`, `delivery-history`.
- **Produces:** the tab and `ChannelCard`; the prototype's demo controls are not shipped.
- **Acceptance:** Each channel state (not configured, needs test, test sent awaiting confirmation, active, Not ready, unreadable) renders from real data; Send test says it sends a fixed sample; a new or changed destination stays inactive until the owner confirms the test; remote view shows redacted values and disables inputs; the dialog works at 400 px with keyboard navigation, tab roles, and `aria-live` status changes; light and dark themes match the prototype.
- **Blocked by:** T13
- **Plan mode:** medium (named unknown: how much of the prototype's demo state needs real mapping, such as the stale and unreadable states)
- **TDD suitable:** partial
- **TDD suitable reason:** states, payloads, and gating are testable; layout, theme, and motion are checked against the OpenDesign preview.
- **Verification:** `npm --prefix frontend run test -- settings schedule`; browser check against the prototype (the project's hidden-tab E2E recipe) at 1280 and 400 px in light and dark.

#### T15 — History and thread for scheduled digests

- [ ] **Do:** Show the Scheduled tag and Start/Continue chat in history, the scheduled date and collection time in the digest header, the highlight on Continue chat, and the latest-digest notice.
- **Consumes:** T12 fields; `HistoryPanel.vue`, `DigestReply.vue`, `Thread.vue`; prototype anchors `history-scheduled-tag`, `history-start-chat`, `history-continue-chat`, `digest-scheduled-meta`, `scheduled-digest-highlight`, `latest-context-notice`.
- **Produces:** the scheduled history flow and thread behavior.
- **Acceptance:** A scheduled result shows Start chat; once a chat exists it shows Continue chat, which opens it, scrolls to and highlights the original digest (existing flash motion, disabled under reduced motion), and shows the notice naming the digest untargeted questions use. The header shows "Scheduled for ..." and "Collected ..." only when they differ. Entry buttons target the scheduled digest.
- **Blocked by:** T12, T13
- **Plan mode:** skip
- **TDD suitable:** partial
- **TDD suitable reason:** button states, targets, and scroll target are testable; the highlight look is verified against the prototype.
- **Verification:** `npm --prefix frontend run test -- history thread`; browser check against the prototype.

### Slice 5 — Live verification

**Exit:** a real Windows task, real email and WeCom delivery, and the WhatsApp readiness state are verified on the owner's machine and recorded in the spec.

#### T16 — Windows and provider verification

- [ ] **Do:** Run the generated script on the target machine and send real messages with the owner's own accounts.
- **Consumes:** T9, T11, T14.
- **Produces:** results recorded in the spec's "To verify before live release" section, with the WeCom byte cap and Twilio limits updated to measured values; a changelog row.
- **Acceptance:** The task runs while signed in and locked, catches up after sleep, the lock prevents overlap, the 30-minute limit stops a hung run, and re-running the script behaves as specified. A real email and WeCom message are accepted and carry correct links. WhatsApp remains Not ready until an approved template exists; if approved, the template text and variable limits are recorded. No secret appears in logs or the task definition. Nothing is sent to anyone but the owner.
- **Blocked by:** T9, T11, T14, T15
- **Plan mode:** skip
- **TDD suitable:** no
- **TDD suitable reason:** real OS scheduling, real providers, and external approval are outside an automated suite; verification only.
- **Verification:** manual checklist from spec acceptance scenarios 4 to 7 and 21, using the owner's own destinations.

## TDD note (implementation)

Per subtask, obey **`TDD suitable`**: **`yes`** means strict **test-driven-development** (red/green/refactor); **`partial`** applies it only to the testable slice; **`no`** means do not force test-first, but still satisfy **Verification**. The T3 extraction from `cli.py` is a behavior-preserving refactor: keep the existing `digest` tests green and do not add a new RED/GREEN pair for it. Type-2 planning → **planning-subtasks**. UI work is `partial`: TDD the behavior core, verify polish and motion manually against the OpenDesign preview.

## Plan changelog

| Date | Change | Kind |
|------|--------|------|
| 2026-12-20 | Initial plan | — |
