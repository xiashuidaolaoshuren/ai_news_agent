# Local scheduled digest delivery through an OS-triggered check

Status: accepted (design; scheduled digest delivery is not implemented)
Date: 2026-12-19

The owner wants one daily AI news digest delivered without opening the app. Earlier discussions explored splitting a delivery worker onto Railway or moving the entire app to Railway with Postgres and Vercel. Building hosted infrastructure before proving that daily scheduled digests are actually used adds operational, security, and migration cost. At the same time, running an unattended scheduler inside a local desktop app creates new failure modes around overlapping processes, uncertain provider outcomes, credential safety, and follow-up context isolation.

## Decision

Build scheduled digest delivery local-first on Windows before considering hosting. Run scheduling through a stateless CLI command (`ai-news-agent scheduled-run --db-path <absolute-path>`) invoked every 15 minutes by Windows Task Scheduler while the owner is signed in (including while locked, with no wake timers). The app generates an inspectable PowerShell setup script for the owner to run manually rather than installing the task itself; re-running the script compares against an existing task, asks confirmation before updating a recognized one, and refuses to overwrite an unrelated task.

Separate **scheduled check** (one 15-minute invocation), **scheduled run** (one local date's obligation), and **delivery attempt** (one provider submission). Guard each local database with an OS-managed nonblocking exclusive file lock and a 30-minute maximum runtime per invocation. Cap generation at two attempts per date for transient failures; a clean empty result (**No eligible results**) ends the day quietly. Midnight ends the window to *start* work for a date, not to finish an invocation already underway. Catch up only existing obligations missed on the same local date; new schedules, time edits, and timezone edits wait for the next future scheduled time.

Prioritize avoiding duplicates over attempting exactly-once delivery across external providers. Report **accepted by provider** rather than inbox receipt. Retry only definite temporary rejections (up to three attempts per channel, spaced at least 15 then 60 minutes apart, honoring longer provider waits). When a crash or timeout leaves acceptance uncertain, mark the channel **Unknown**, stop automatic retries, and offer no manual resend in v1. Changing a channel's destination cancels any pending same-day retry.

Require a fixed-sample test and explicit owner confirmation (**I received the test**) before activating a new or changed destination. Keep all delivery management, test sends, and script generation local-only (loopback plus owner token when configured), with redacted status only for remote callers. Treat `SMTP_PASSWORD`, `WECOM_WEBHOOK_URL`, `TWILIO_ACCOUNT_SID`, and `TWILIO_AUTH_TOKEN` as write-only `Provider credential` overrides under ADR-0014. Require custom SMTP over verified TLS and fresh credential authorization if the SMTP host or port changes. Keep WhatsApp gated behind an approved production template and sample confirmation with no free-form fallback.

Isolate scheduled digests from existing follow-up contexts. A scheduled run creates no browser Session and never replaces **Shared-interface context** (manual CLI follow-up), even if an on-demand chat is later deleted. Opening a scheduled digest in history offers **Start chat** (one dedicated Session seeded from saved evidence) and then **Continue chat**, which jumps to and highlights the original digest without changing the conversation's latest context (consistent with ADR-0015).

The schedule owns its source selection and optional topic (defaulting to Juya stories, with **Juya all** capped at 20 stories unattended), while global source profiles and output language remain live (ADR-0013). Compact messages select one headline per source first while preserving original ranks.

## Considered options (rejected)

- Split scheduler/worker on Railway with local follow-up app — adds digest synchronization, config push, and two runtime environments before demand is proven.
- Move the whole app to Railway, Postgres, and Vercel first — requires a large SQLite-to-Postgres migration and remote hardening prerequisites (ADR-0014 decision 6) before validating whether scheduled digests are used.
- In-process scheduler inside FastAPI — requires keeping the web server running and does not work when the app is closed.
- SQLite lease with expiry/heartbeat — sleep and resume can let a stale process overlap a new lease owner; an OS-managed file lock is simpler and released automatically on crash.
- Automatically retry `Unknown` outcomes or allow manual resend in v1 — risks duplicate messages and extra provider charges when acceptance cannot be verified.
- Use live digests for **Send test** or skip confirmation — a mistyped address or wrong group webhook could receive personal digest content unattended.
- Register the Windows task directly from the app — hides OS configuration and makes updates less transparent than an inspectable PowerShell script.
- Allow wake timers or pre-sign-in execution — wake timers disturb sleep every 15 minutes; pre-sign-in execution adds account, network, and encryption-key setup beyond v1.
- Let scheduled digests replace CLI `Shared-interface context` or auto-create daily Sessions — background runs would silently shift manual follow-up context or clutter the sidebar with unused conversations.
- Linux/macOS support in v1 — unverified cron and launchd examples would promise behavior (locks, wake, timeouts) not tested in this version.

## Consequences

- Delivery interfaces, renderers, delivery records, schedule configuration, and credential handling stay independent of the OS tick, so a future hosted version can replace the tick with an in-service scheduler.
- ADR-0014's credential rules extend to delivery services and non-secret routing controls; remote callers see redacted status only.
- ADR-0015's targeted follow-up rules extend cleanly to on-demand scheduled-digest chats without moving latest context.
- **Shared-interface context** is narrowed: being outside a browser Session is no longer sufficient because scheduled digests are excluded.
- Exact provider limits (Twilio template approval and variable limits, WeCom Markdown byte cap) and Windows Task Scheduler behavior remain explicitly marked for verification before live release.

Details and acceptance scenarios: [Scheduled digest delivery design](../superpowers/specs/2026-12-06-scheduled-digest-delivery-design.md).
