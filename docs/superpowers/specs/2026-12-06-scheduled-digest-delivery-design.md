# Scheduled digest delivery (local first)

Status: in progress (Slices 1–4 implemented; Slice 5 live verification pending)
Date: 2026-12-06 (revised 2026-12-19: rescoped to local v1, then updated with grilling decisions)
Review: grilling completed 2026-12-19; provider-specific facts listed under [To verify before live release](#to-verify-before-live-release).
Vocabulary: [GLOSSARY.md](../../../GLOSSARY.md). Adds **Digest schedule**, **Scheduled run**, **Scheduled check**, **Delivery channel**, **Delivery attempt**, **Delivery record**, and **Scheduled digest**, and narrows **Shared-interface context** and **Provider credential**.
Decision: [ADR-0017](../../adr/0017-local-scheduled-digest-delivery.md).
Related: [ADR-0013](../../adr/0013-global-source-profiles.md), [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md), [ADR-0015](../../adr/0015-targeted-followups-and-request-identity.md), [Settings and credentials](archive/2026-10-20-settings-and-credentials-design.md).

## Goal and status

Let the owner receive one digest a day through email, WeChat (via WeCom), and WhatsApp (via Twilio) without opening the app. The first version runs entirely on the owner's Windows machine. Its purpose is also to learn whether scheduled digests are actually used before any hosted deployment is built; see [Future hosted version](#future-hosted-version).

This document records the agreed design, not an implementation plan. It does not claim that any scheduling, delivery, or schedule-settings capability exists today.

## Findings from the current implementation

Inspected on 2026-12-06, 2026-12-19, and during grilling:

- [`graph/workflow.py`](../../../src/ai_news_agent/graph/workflow.py) runs the digest pipeline and does not depend on FastAPI, sessions, or the frontend. A scheduled run can call it directly.
- [`cli.py`](../../../src/ai_news_agent/cli.py) `digest` already composes everything a scheduled run needs: `DigestStore`, `SourceSettingsService`, `CredentialsProvider`, `build_connectors`, `build_chat_model`, `run_digest`, then credential-health recording. A new command can reuse this composition rather than duplicate it.
- [`cli.py`](../../../src/ai_news_agent/cli.py) defaults to a database path relative to the current working directory. Task Scheduler can start in another directory, so `scheduled-run` must require an explicit absolute `--db-path`.
- [`llm.py`](../../../src/ai_news_agent/llm.py) guarded HTTP clients allow individual operations to wait up to 600 seconds, which is not a bound on the whole digest.
- [`rendering.py`](../../../src/ai_news_agent/rendering.py) offers Markdown and plain-text renderers, including editorial Juya output. It has no HTML renderer, no length-bounded renderer, and no per-channel formatting.
- [`CredentialsProvider`](../../../src/ai_news_agent/credentials.py) stores encrypted overrides with an `unreadable` state, but only for a fixed set of known credential names (`CREDENTIAL_ENV_NAMES`, `LLM_ENV_NAMES`). Channel secrets require extending that set.
- Credential writes through Settings are loopback-only in local mode ([`api/auth.py`](../../../src/ai_news_agent/api/auth.py)). Delivery controls follow the same rule, extended to non-secret routing fields such as SMTP host and destinations.
- [`source_settings.py`](../../../src/ai_news_agent/source_settings.py) requires confirmation before summarizing more than 20 Juya stories under **Juya all**.
- [`repositories/digest_store.py`](../../../src/ai_news_agent/repositories/digest_store.py) selects the latest digest with `session_id IS NULL` for CLI follow-ups. Scheduled digests must be excluded from that default.
- [`services/session_service.py`](../../../src/ai_news_agent/services/session_service.py) rejects targeted follow-ups if the digest does not belong to that conversation, and [History show](../../../GLOSSARY.md) is read-only. Scheduled digests therefore need an explicit on-demand chat association.
- Nothing in the codebase sends email or chat messages, runs on a schedule, or records a delivery.

## Scope

In scope for v1:

- One **digest schedule** for the single owner: enabled flag, time of day, IANA timezone, source selection, optional topic, and enabled channels.
- A **scheduled check** CLI command (`ai-news-agent scheduled-run`) triggered by Windows Task Scheduler every 15 minutes.
- A generated, inspectable PowerShell setup script for the owner to run manually.
- Three **delivery channels**: email (custom SMTP over verified TLS), WeChat through a WeCom group bot webhook, and WhatsApp through Twilio with a pre-approved production template (gated behind a readiness check).
- One confirmed destination per channel.
- **Delivery records** tracking scheduled runs, delivery attempts, provider acceptance, retries, `Unknown` outcomes, and separate test sends.
- Local-only Settings controls for schedule, destinations, credentials, test sends, status, and script generation.
- On-demand dedicated conversation (**Start chat** / **Continue chat**) from a saved scheduled digest in history.

Out of scope for v1:

- Any hosted deployment, remote worker, or database change (see [Future hosted version](#future-hosted-version)).
- Linux (cron) and macOS (launchd) support or unverified setup examples.
- Waking the PC from sleep, or running after reboot before Windows sign-in.
- A public page for a digest. WhatsApp messages therefore carry no "read more" link.
- Multiple users, multiple schedules, multiple destinations per channel, per-recipient preferences, or unsubscribing.
- Manual resend for an `Unknown` outcome.
- Personal WeChat automation through unofficial libraries.
- WhatsApp free-form messaging outside an approved template.
- Replies from a channel, or any inbound webhook.
- Automatic installation of the Windows scheduled task by the app.
- Operational failure alerts sent over delivery channels or desktop notifications.

## Core concepts

The design separates three things so retries and status reporting stay clear:

- **Scheduled check:** one invocation of `ai-news-agent scheduled-run` (typically every 15 minutes). Updates `last_checked_at` unless run with `--dry-run`.
- **Scheduled run:** one local calendar date's digest obligation (generation, persistence, and per-channel dispatch). A retry is not a new scheduled run or a new daily digest.
- **Delivery attempt:** one submission of a rendered message to a provider for one channel.

## Scheduling, timing, and catch-up

- Windows Task Scheduler invokes `ai-news-agent scheduled-run --db-path <absolute-path>` every 15 minutes while the owner is signed in (including when the screen is locked). Neither the browser nor FastAPI needs to be running.
- Task settings allow a missed start to run after normal wake, with **wake timers disabled** so the PC is never woken every 15 minutes overnight.
- Each invocation is stateless apart from SQLite and the lock file.
- **Due rule:** a scheduled date is due when the schedule is enabled, the current time in the schedule's saved IANA timezone is at or past that date's effective due time, and the obligation for that date was already active when its due time passed (no completed run exists for that local date).
- **New schedules and edits:** enabling a schedule, changing its time, or changing its timezone takes effect at the **next future scheduled time**. Catch-up applies only to an existing obligation that was already active when its due time passed. It never repeats a processed date or catches up an already-past time in a newly chosen timezone. Settings previews the computed next due time before saving.
- **DST transitions:** the saved timezone is authoritative (it does not follow Windows when traveling). If a local scheduled time does not exist in a spring-forward gap, use the first valid instant after the gap (for example, 02:30 becoming 03:00). If a local time occurs twice in a fall-back repeat, use the first occurrence. After that instant passes, the date stays due until work starts or the date ends. Never run twice for the same local date.
- **Same-day catch-up and midnight crossing:** a missed run is caught up on the first eligible check on the **same local date**. A day with no check before midnight is recorded as missed and is not started the next day. Midnight is the cutoff for *starting* work for that date, not for finishing an invocation already underway: a run started at 23:50 keeps its full 30-minute limit, and its **scheduled date** remains the original date even when it finishes after midnight.
- **News freshness:** collection uses each source's normal time window when collection actually starts, not "as of" the scheduled time. The digest and messages distinguish the scheduled date from the actual collection time. Consecutive digests may overlap after a late catch-up.

## Concurrency, limits, and generation retries

- **Active-run guard:** one OS-managed nonblocking exclusive file lock per local database, held for the full invocation. A competing invocation exits cleanly without doing work. If a process crashes, the OS releases the lock even if the lock file remains on disk.
- **Maximum runtime:** **30 minutes per invocation**, covering collection, summarization, persistence, and delivery. Overlapping 15-minute checks exit while the lock is held.
- **Generation attempts:** at most **2 generation attempts per scheduled date** for transient failures (timeouts, crashes, or all sources temporarily unavailable before a usable digest is saved). Once a usable digest is persisted, delivery retries reuse it and never regenerate.
- **Quiet days:** if every selected source completes successfully and returns no matching items, record **No eligible results**, send nothing, and stop for the day. If *some* sources fail and the rest return no matches, that is not a clean empty result; apply the transient-failure rule instead.
- **Partial results:** if at least one selected source returns eligible entries and at least one source fails, persist and deliver the partial digest and state which sources failed (matching interactive partial-results rules).
- **Persistence first:** the digest is persisted before any delivery attempt. A delivery failure never removes or alters the persisted digest.

## Sources, Juya, and message content

- **Source selection and topic:** owned by the digest schedule (defaulting to Juya only). A scheduled run never follows the last browser conversation.
- **Profiles and language:** global **source profiles** and **output language** stay live (ADR-0013). Changing a source's global item count or the output language changes subsequent scheduled digests without editing the schedule.
- **Juya mode:** scheduled runs always use **individual Juya bulletin stories** (one story per saved rank) so every headline in compact messages corresponds to its own `dN:rN` reference and follow-up target.
- **Juya all cap:** if the global Juya profile is set to **Juya all**, unattended scheduled runs cap summarization at **20 stories** using normal ranking (no interactive confirmation is possible). Settings displays this scheduled cap, and the digest reports how many stories were omitted by the cap.
- **Compact message selection:** WeCom and WhatsApp select **one headline per source first**, then a second from each source if space allows, retaining original saved **display ranks** (for example, `#1`, `#6`, `#11`). Email carries the full digest. WeCom includes each selected item's source link.
- **Truncation and omission counts:** compact renderers truncate by whole items only, never mid-item or mid-link. When a message omits saved entries for size limits, it states how many saved entries remain in the app, distinct from any stories omitted at generation time by the Juya cap.
- **Untrusted source content:** source content is escaped for each channel's format (HTML for email, Markdown for WeCom) so a source cannot inject markup or links the renderer did not produce. Messages carry the digest's own source links only.

## Digest schedule record

One record stored in SQLite, edited through local Settings:

- enabled flag
- time of day and IANA timezone (a new schedule starts in the machine's own zone, or UTC when that cannot be read; an existing schedule keeps its saved zone)
- source selection and optional topic (defaulting to Juya only)
- enabled channels and non-secret channel configuration (one destination per channel, SMTP host and port, TLS mode, Twilio sender and template identifier)
- destination confirmation state per channel (confirmed destination fingerprint / timestamp; reset whenever the destination changes)
- next-due baseline so schedule edits, enables, and timezone edits wait for the next future due time
- `last_checked_at` timestamp (updated by every non-dry-run `scheduled-run` invocation)

Validation rejects an unknown timezone, an unknown source, invalid TLS configuration, or enabling a channel whose configuration or sample confirmation is incomplete. Settings must still allow saving an incomplete or unconfirmed channel configuration so the owner can test it without activating scheduled sends for it.

## Delivery channels

All channels implement one interface: given a rendered message and a destination, submit it and return one of: **accepted** (with optional provider message identifier), **retryable rejection**, **permanent failure**, or **unknown outcome** (unclear whether the provider accepted the submission).

| Channel | Transport | Message | Constraint |
|---|---|---|---|
| Email | Custom SMTP over verified TLS (implicit TLS or mandatory STARTTLS; never plaintext) | Full digest as HTML with a plain-text alternative | One recipient address; changing SMTP host/port requires fresh credential authorization |
| WeChat | WeCom group bot webhook | Compact Markdown: one headline per source first, original ranks, source links | One webhook (one group); byte-bounded (verify exact cap); count UTF-8 bytes, not characters |
| WhatsApp | Twilio WhatsApp API | Approved production template with date and headlines | One destination number; no public link target locally; gated until approved template is configured and confirmed |

Rules:

- Channels are independent. One failing or `Unknown` channel does not block others, and a retry targets only the eligible failed channel.
- Labels in Settings and logs say **accepted by provider**, not "delivered to inbox", because provider acceptance does not prove final receipt.
- **WhatsApp readiness:** v1 includes the Twilio integration tested with fakes. Until an approved production template is configured and its sample is confirmed, the channel shows **Not ready** and is skipped. There is no free-form fallback, and a Twilio sandbox trial does not unlock production scheduled sends.
- Personal WeChat is not a channel. A WeCom group can be viewed in personal WeChat through WeCom's own linking.

## Delivery records, idempotency, and recovery

- Every **delivery record** distinguishes scheduled sends from test sends.
  - Scheduled delivery records are keyed by `(scheduled_date, channel, "scheduled")`.
  - Test records each have their own record so repeated tests never overwrite each other or consume the scheduled slot.
- A scheduled delivery for `(scheduled_date, channel)` can be accepted at most once.
- **Retry policy (definite temporary rejections only):** up to **3 attempts per channel** within the scheduled date, with minimum waits of **15 minutes** after attempt 1 and **60 minutes** after attempt 2. Honor a longer provider-requested wait (such as `Retry-After`). No retry starts after the scheduled date ends.
- **Unknown outcome:** after a crash, timeout, or dropped connection where acceptance cannot be confirmed, mark the channel **Unknown** and **do not automatically retry**. There is **no manual resend** for `Unknown` in v1. The saved digest stays available in history and other channels continue.
- **Permanent failure:** mark failed immediately and do not retry.
- **Destination edit during pending retry:** changing a channel's destination cancels any pending same-day retry for that channel (neither the old nor the new destination receives today's digest). The run rechecks the destination right before submitting a retry because an invocation can remain active for up to 30 minutes. Messages already submitted cannot be recalled.
- Each record stores status, attempt count, timestamps, the digest it concerns (for scheduled sends), provider message identifier when returned, and a redacted error summary.

## Send test and destination activation

- **Send test** transmits a **fixed sample** message with clearly labeled sample headlines through the real channel renderer and transport. It sends no personal digest content, performs no collection, and is never retried automatically.
- **Confirmation gate:** a new or changed destination stays inactive for scheduled sends until a test is accepted and the owner clicks **I received the test** in Settings. This is an owner confirmation check, not cryptographic proof of ownership.
- Changing a channel's destination resets its confirmation state.
- For custom SMTP, changing the server hostname or port requires fresh credential authorization so a saved password is never reused with a different server.

## Credentials and security boundary

- **Local-only management:** editing delivery settings, sending tests, confirming destinations, and generating the Windows setup script require a local loopback connection (plus the owner token when configured). Remote access to delivery information is limited to redacted status.
- **Provider credentials:** extend `CredentialsProvider`'s known-name set with four write-only secrets following [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md):
  - `SMTP_PASSWORD`
  - `WECOM_WEBHOOK_URL` (contains its bot key)
  - `TWILIO_ACCOUNT_SID`
  - `TWILIO_AUTH_TOKEN`
- A saved channel secret that cannot be decrypted blocks that channel and reports `unreadable`; it never falls back to an environment value silently (ADR-0014 decision 3).
- `scheduled-run` resolves credentials exactly as `digest` does, using the same `<database>.key` sidecar or `AI_NEWS_AGENT_SECRET_KEY`.
- **Redaction:** API responses, logs, delivery records, and UI errors never reveal secret values and redact provider error bodies.
- **Credential health:** timeouts and transient network failures affect delivery status only, not credential health. Explicit authentication rejections from a provider flag credential health.
- **No secrets in scripts or task arguments:** the generated PowerShell script and Task Scheduler entry contain only paths and flags, never credentials.

## Follow-up and conversation isolation

- A scheduled run creates **no browser Session**.
- Scheduled digests are tagged as scheduled in storage and the UI without breaking `dN:rN` references or historical digest search.
- **CLI isolation:** scheduled digests **never** replace the CLI's manual follow-up context (`Shared-interface context`), even after any chat created for them is deleted.
- **On-demand chat:** opening a scheduled digest from history shows **Start chat**, which creates one dedicated browser Session seeded from the saved digest (preserving original ranks and evidence without re-collecting).
- **One chat per scheduled digest:** once created, revisiting that scheduled digest shows **Continue chat** and reopens the same Session. If that Session is deleted, the digest remains in history and **Start chat** is offered again.
- **Focus without changing latest context:** if that Session now contains a newer digest, **Continue chat** jumps to and highlights the original scheduled digest. Its entry buttons still target the original digest; untargeted questions continue to use the conversation's latest digest, with that context made visible (consistent with [ADR-0015](../../adr/0015-targeted-followups-and-request-identity.md)).

## CLI and Windows Task Scheduler setup

Command contract:

- `ai-news-agent scheduled-run --db-path <absolute-path> [--dry-run]`
- `--db-path` is required, must be absolute, and must point to an existing database file; fail visibly if missing or relative.
- `--dry-run` is read-only: reports whether a run is due, what it would do, and why, without collecting, sending, taking the run lock, or updating `last_checked_at`.
- No `--force` flag.
- **Exit codes:** `0` when nothing was due or all attempted channels were accepted (or cleanly finished with **No eligible results**); non-zero when generation failed, a channel ended failed or `Unknown`, or `--db-path` / configuration was invalid.

Windows setup script:

- Local Settings generates an inspectable **PowerShell setup script** using the resolved executable, working directory, and absolute database path. The app never installs the task itself.
- The script registers the 15-minute repeating task for the **current Windows user**, **without elevation**, **signed in (including while locked)**, with **no wake timers**, and with missed-start recovery enabled.
- Re-running the script **compares** against any existing task of the same name:
  - Identical settings: do nothing.
  - Recognized scheduler task with differences: show changes and require confirmation before updating.
  - Unrelated task: refuse to overwrite.
- Settings never assumes that generating or downloading the script installed the task; it reports the actual `last_checked_at` timestamp and warns when stale.

## Settings section

A "Scheduled digest" section in the existing Settings dialog (controls local-only; remote read-only redacted status):

- Edits schedule (enabled, time, IANA timezone, sources, optional topic) and previews the next due time before saving.
- Shows the live global source profiles / output language note and the scheduled Juya all cap (20 stories).
- Configures channels (one destination each, custom SMTP with verified TLS), write-only secrets, and **Send test** with **I received the test** confirmation.
- Shows **Not ready** for WhatsApp until an approved production template is configured and confirmed.
- Keeps **last check** separate from **last delivery outcome** (so a quiet "nothing due" check never hides an earlier failure or `Unknown` result).
- Shows a stale-check warning when no check has occurred recently, with access to the generated PowerShell script and setup guide.
- Lists recent delivery records and test records, labeled as accepted/rejected/failed/unknown.
- New backend routes follow existing Settings conventions (owner token when configured, loopback-only management, OpenAPI contract for the generated frontend client).

## Failure behavior

- **PC asleep at scheduled time:** no wake; runs on the first eligible check after normal wake if still the same local date.
- **PC off past midnight:** recorded as missed; nothing sent late the next day.
- **Reboot before sign-in:** waits until owner signs in; then catches up if still the same local date.
- **LLM unreadable or not configured:** run fails with that reason; nothing is sent.
- **All sources fail / transient generation error:** up to 2 generation attempts on the same date.
- **Every source succeeds with no matches:** **No eligible results**; send nothing and stop for the day.
- **Some sources fail, others return no matches:** treated as transient failure, not a clean empty day.
- **Partial results:** persisted and delivered with failed sources named.
- **SMTP / WeCom / Twilio temporary rejection:** retryable up to 3 attempts (15m, then 60m, or longer provider wait) within the scheduled date; other channels unaffected.
- **Timeout / crash during send:** marked **Unknown**; no automatic retry; no manual resend in v1.
- **Channel secret unreadable:** blocks that channel only; other channels continue.
- **Auth rejection from provider:** marks credential health; timeouts do not.
- **Process crash during generation:** OS releases the file lock; next check recovers using remaining generation budget or reuses a saved digest.
- **Notification:** failures stay local in Settings and Task Scheduler history.

## Acceptance scenarios

1. Schedule is 08:00 Asia/Shanghai with confirmed email and WeCom. Checks fire at 08:00, 08:15, and later. One digest is generated and persisted, one email and one WeCom message are accepted, and later checks exit 0 with no duplicates.
2. SMTP returns a temporary rejection at 08:00. WeCom is accepted. Email is NOT retried before 08:15, retried up to 3 attempts (15m then 60m, honoring longer provider waits) on the same date without regenerating the digest or resending to WeCom.
3. A send times out after submission. That channel is marked **Unknown**, is never retried automatically, offers no manual resend in Settings, and other channels continue.
4. Two invocations overlap. One holds the OS file lock; the other exits cleanly with no work and no duplicate send.
5. An invocation exceeds 30 minutes and is stopped. Its lock is released and the next check handles recovery within budget.
6. The PC sleeps until 09:40 the same day. The first check after wake runs once, collects fresh news, and distinguishes scheduled date from collection time. If it stays off until the next day, the earlier day is recorded as missed.
7. A check starts at 23:50 on Monday. It is allowed to finish within 30 minutes after midnight with scheduled date Monday; no new Monday attempt starts after midnight.
8. Enabling an 08:00 schedule at 13:00, or changing the timezone so the new zone is already past due, waits for the next future scheduled time. Settings previews that time before saving.
9. Spring-forward missing time (02:30 -> 03:00) runs at 03:00; fall-back repeated time (01:30 twice) runs at the first occurrence and never twice.
10. Generation fails transiently at 08:00. One retry runs on the next eligible same-day check (2 total). A clean empty result (**No eligible results**) stops immediately for the day.
11. Juya global profile is set to **Juya all** with 34 eligible stories. Scheduled run summarizes up to 20, reports 14 omitted by cap. WeCom fits 5 of those 20, selects one headline per source first preserving saved ranks, and distinguishes the 15 saved entries omitted for size from the 14 omitted by cap.
12. Source content contains HTML and Markdown control characters. Email and WeCom escape it as literal text.
13. Changing a channel's destination while a retry is pending cancels today's delivery to both old and new destinations, resets confirmation, and waits for a confirmed test.
14. **Send test** sends a fixed sample, creates its own test record, and does not consume today's scheduled delivery. A new destination stays inactive until **I received the test** is clicked.
15. WhatsApp without an approved production template shows **Not ready** and is skipped; no free-form fallback; sandbox does not unlock production.
16. Changing the SMTP host or port requires fresh credential authorization before reusing `SMTP_PASSWORD`. Plaintext SMTP is rejected.
17. A saved SMTP password is `unreadable`. Email reports `unreadable` and sends nothing; other channels proceed. An auth rejection flags credential health; a timeout does not.
18. No secret value appears in any API response, log line, delivery record, error, or generated PowerShell script.
19. A scheduled digest never changes the CLI's manual follow-up context (`Shared-interface context`), even after deleting its on-demand chat.
20. Opening a scheduled digest in history offers **Start chat** (one dedicated Session, no re-collection), then **Continue chat**. If that Session now has a newer digest, **Continue chat** jumps to and highlights the original without changing latest context.
21. Running the generated PowerShell script again does nothing if unchanged, shows differences and asks confirmation for a recognized task, and refuses to overwrite an unrelated task.
22. Settings keeps **last check** separate from **last delivery outcome** and warns when checks are stale. A non-loopback caller cannot edit delivery settings, send tests, or generate the setup script.

## Test strategy to plan for

`TDD suitable: partial`.

- **Strict TDD slices:** due-time calculation across timezones and DST, next-future-time baseline on edits, same-day catch-up and midnight crossing, OS file lock and 30-minute cutoff handling, 2-attempt generation budget, quiet-day vs partial-failure classification, delivery idempotency keys, `Unknown` no-retry policy, 3-attempt spaced retry backoff (including `Retry-After`), destination-change cancellation, confirmation gate, byte-bounded truncation and one-per-source selection, omission-count formatting, escaping, SMTP TLS validation and host-change auth reset, credential redaction, and CLI `--db-path` / `--dry-run` contract.
- **Fake transport tests:** fake SMTP (with TLS and auth rejection paths) and fake HTTP servers for WeCom and Twilio.
- **Frontend tests:** Settings section (local-only state, previewed next due time, test/confirm flow, separate last-check vs last-outcome, `Not ready` WhatsApp) and history **Start chat** / **Continue chat** highlight behavior.
- **Verification (not TDD):** visual layout, real Windows Task Scheduler execution (locked screen, wake recovery, PowerShell compare-and-confirm script), and live provider checks (opt-in, clearly marked).

## To verify before live release

External provider and OS details that cannot be decided by preference and must be checked during implementation or live verification:

- Exact Twilio WhatsApp production template text, variable limits, and approval timing.
- Exact WeCom group bot webhook Markdown byte cap and live formatting/link behavior.
- End-to-end Windows Task Scheduler behavior on the target machine (signed-in locked execution, 30-minute execution limit, missed-start recovery after sleep, database and `.key` sidecar access, PowerShell script compare/confirm).

## Future hosted version

Not part of v1. Recorded so the local work does not preclude it and so the decision is not lost.

Reuse: the delivery interface, per-channel renderers, delivery records, schedule model, and credential handling are intended to carry over unchanged. Only the 15-minute operating-system tick would be replaced by an in-service scheduler.

Discussed hosted shape (2026-12-06 to 2026-12-19), still to be grilled and written up as separate specs and ADRs if pursued:

- The whole app, not just the scheduler, on Railway: a single owner-only instance with the scheduler inside the FastAPI lifecycle, so there is one database and no digest sync.
- Railway Postgres on the private network (no public endpoint) instead of SQLite. This is a separate, larger milestone (nine raw-`sqlite3` modules, PRAGMA migrations, test fixtures, and fake mode). Supabase was considered and set aside.
- The frontend on Vercel as a public static bundle, with the API behind Cloudflare Access plus the owner token (or a verified rewrite). Preview deployments must not reach the production API.
- Prerequisites from ADR-0014 decision 6 that do not exist today and would be required before exposure: throttling of failed authentication, bounded request bodies, and bounded concurrent paid operations. Also CSP, Markdown/HTML rendering review, Fernet key as a platform secret, and tested backups.
- Repository hygiene for deploy-on-push: CI with a Postgres service, protected `main`, secret scanning with push protection, Dependabot, no secrets in fork-triggered workflows.
- A WhatsApp "read more" link would require an unauthenticated, unguessable, read-only share page exempt from the access layer.

Signals that would justify revisiting hosting: scheduled digests are read regularly, the owner's machine is often off at the scheduled time, or reading and following up from a phone becomes a real need.
