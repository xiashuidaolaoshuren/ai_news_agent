# Scheduled digest delivery (local first)

Status: draft; not implemented; not yet grilled
Date: 2026-12-06 (revised 2026-12-19: scope reduced to a local version; hosted design moved to [Future](#future-hosted-version))
Review: pending a grilling session on the open questions below.
Vocabulary: [CONTEXT.md](../../../CONTEXT.md). New terms introduced here (**Digest schedule**, **Scheduled run**, **Delivery channel**, **Delivery record**) are proposed and must be added to CONTEXT.md once agreed.
Decision: an ADR (proposed "Local scheduled delivery through an OS-triggered tick") is to be written after review.
Related: [ADR-0013](../../adr/0013-global-source-profiles.md), [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md), [Settings and credentials](2026-10-20-settings-and-credentials-design.md).

## Goal and status

Let the owner receive one digest a day through email, WeChat, and WhatsApp without opening the app. The first version runs entirely on the owner's machine. Its purpose is also to learn whether scheduled digests are actually used before any hosted deployment is built; see [Future](#future-hosted-version).

This document records proposed behavior. It is a design specification, not an implementation plan. It does not claim that any scheduling, delivery, or schedule-settings capability exists today. Numerical limits and engineering details marked as open still require grilling and implementation planning.

## Findings from the current implementation

Inspected on 2026-12-06 and 2026-12-19:

- [`graph/workflow.py`](../../../src/ai_news_agent/graph/workflow.py) runs the digest pipeline and does not depend on FastAPI, sessions, or the frontend. A scheduled run can call it directly.
- [`cli.py`](../../../src/ai_news_agent/cli.py) `digest` already composes everything a scheduled run needs: `DigestStore`, `SourceSettingsService`, `CredentialsProvider`, `build_connectors`, `build_chat_model`, `run_digest`, then credential-health recording. A new command can reuse this composition rather than duplicate it.
- [`rendering.py`](../../../src/ai_news_agent/rendering.py) offers Markdown and plain-text renderers, including editorial Juya output. It has no HTML renderer, no length-bounded renderer, and no per-channel formatting.
- [`CredentialsProvider`](../../../src/ai_news_agent/credentials.py) stores encrypted overrides with an `unreadable` state, but only for a fixed set of known credential names (`CREDENTIAL_ENV_NAMES`, `LLM_ENV_NAMES`). Channel secrets therefore require extending that set; they are not accepted today.
- Credential writes through Settings are loopback-only in local mode ([`api/auth.py`](../../../src/ai_news_agent/api/auth.py)). Channel secrets follow the same rule.
- Nothing in the codebase sends email or chat messages, runs on a schedule, or records a delivery.

## Scope

In scope for this version:

- One **digest schedule** for the single owner: enabled flag, time of day, timezone, source selection, enabled channels, and recipients.
- A **scheduled run** command that an operating-system task starts on a fixed short interval.
- Three **delivery channels**: email (SMTP), WeChat through a WeCom group bot webhook, and WhatsApp through Twilio with a pre-approved template.
- **Delivery records** that make each (local date, channel) delivery happen at most once.
- A Settings section to edit the schedule and channel configuration, show channel status, and send a test.

Out of scope for this version:

- Any hosted deployment, remote worker, or database change (see [Future](#future-hosted-version)).
- A public page for a digest. WhatsApp messages therefore carry no "read more" link.
- Multiple users, multiple schedules, per-recipient preferences, or unsubscribing.
- Personal WeChat automation through unofficial libraries.
- WhatsApp free-form messaging outside an approved template.
- Replies from a channel, or any inbound webhook.
- Registering the operating-system task from the app.

## How a scheduled run works

```text
OS task (every 15 min) -> ai-news-agent scheduled-run
    read schedule (SQLite)
    not enabled, or not yet due, or already delivered today -> exit
    otherwise: run digest pipeline -> persist -> render per channel -> send -> write delivery records
```

- The owner installs one operating-system task, once, that runs `ai-news-agent scheduled-run` about every 15 minutes. Documentation provides the Windows Task Scheduler command and the cron and launchd equivalents. The task settings should allow a missed start to run as soon as possible after the machine wakes.
- Each invocation is stateless apart from SQLite. It reads the schedule and the delivery records, decides whether a run is due, and exits when it is not.
- A run is due when the schedule is enabled, the current time in the schedule's timezone is at or past the scheduled time, and no completed run exists for the current local date.
- A run missed because the machine was off is run on the next invocation that occurs on the same local date. A day with no invocation after the scheduled time is skipped and recorded as missed, not sent late on the next day. (Open question 2.)
- Only one scheduled run may be active at a time. An invocation that finds one active exits without work. The guard must survive a crashed run. (Open question 1.)
- The run uses the schedule's source selection and topics, falling back to the owner's existing source profiles and output language for anything unset. It does not use a conversation or session.
- The digest is persisted before any delivery. A delivery failure never removes or alters the persisted digest, and the digest remains openable in the normal history.
- The digest is a normal digest. It appears in history and can be followed up on in the UI like any other, and is tagged as scheduled so the UI can distinguish it.
- A scheduled run is bounded like an interactive digest: the existing source limits apply, and a run that exceeds a maximum duration is stopped and recorded as failed. (Open question 5.)
- The command exits 0 when nothing was due or all attempted channels succeeded, and non-zero when a channel failed permanently or the pipeline failed, so the operating-system task history reflects problems.

The 15-minute interval means a delivery may arrive up to one interval after the scheduled time. That is acceptable for a daily digest and avoids needing exact OS-level timing or an OS-task registration from the app.

## Digest schedule

One record stored in SQLite, edited through Settings:

- enabled flag
- time of day and IANA timezone; a run fires at most once per local calendar day
- source selection and optional topics, or "use the owner's source profiles"
- enabled channels and, per channel, the recipient fields that are not secret (for example email addresses, the Twilio destination number)
- a last-checked timestamp written by every `scheduled-run` invocation, used to show whether the operating-system task appears to be running

Saving the schedule takes effect on the next invocation. Validation rejects an unknown timezone, an unknown source, a channel with missing required configuration, and an enabled schedule with no usable channel.

Daylight-saving transitions and a schedule time that does not exist or occurs twice on a given date must still produce exactly one run for that local date. (Open question 3.)

## Delivery channels

All channels implement one interface: given a rendered message and a recipient, send it and return a result distinguishing success, retryable failure, and permanent failure. Each channel has its own renderer; none reuses the web UI's presentation.

| Channel | Transport | Message | Constraint that shapes the design |
|---|---|---|---|
| Email | SMTP over TLS | Full digest as HTML with a plain-text alternative | Provider sending limits |
| WeChat | WeCom group bot webhook | Compact Markdown: top headlines with links | WeCom Markdown messages have a size cap (about 4096 bytes); count bytes, not characters, because Chinese text is multi-byte |
| WhatsApp | Twilio WhatsApp API | Approved template with variables: date and headlines | Business-initiated messages outside the 24-hour window must use a pre-approved template; variable length is limited; no public link target locally |

Rules:

- Channels are independent. One failing channel does not block another, and a retry targets only the failed channel.
- A compact renderer truncates by whole items, never mid-item or mid-link, and states how many items were omitted.
- Source content is untrusted. It is escaped for each channel's format (HTML for email, Markdown for WeCom) so a source cannot inject markup or links the renderer did not produce.
- A WhatsApp channel without an approved template is reported as **not ready** and skipped. It is never replaced by free-form text. The Twilio sandbox is acceptable for trials but not treated as a configured production channel.
- Personal WeChat is not a channel. A WeCom group can be viewed in personal WeChat through WeCom's own linking.
- Rendered messages carry the digest's own source links only.

## Credentials and configuration

- Channel secrets are provider credentials: SMTP password, WeCom webhook URL (it contains its key), Twilio account SID and auth token. They are stored through `CredentialsProvider` with the same encryption, `unreadable`, and loopback-only-write rules as other credentials (ADR-0014). The set of known credential names is extended accordingly.
- A saved channel secret that cannot be read blocks that channel and reports `unreadable`; it never falls back to an environment value silently (ADR-0014 decision 3).
- The scheduled-run command resolves credentials exactly as `digest` does, so it needs the same `<database>.key` or `AI_NEWS_AGENT_SECRET_KEY` as the service.
- API responses, logs, and the status view show only whether each secret is configured, never its value. Errors from SMTP, WeCom, and Twilio are redacted before being stored or shown, including recipient addresses and numbers beyond what is needed to identify the channel.
- Non-secret channel fields (recipients, SMTP host and port, Twilio sender and template identifier) are stored with the schedule.

## Delivery records and idempotency

- A **delivery record** is stored per (local date, channel, scheduled-or-test). It holds status, attempt count, timestamps, the digest it concerns, a provider message identifier when given, and a redacted error summary.
- A scheduled delivery for a given (local date, channel) succeeds at most once. A duplicate invocation, a retry, or a catch-up finds the existing record and does not resend.
- Retryable failures are retried on later invocations the same local date, up to a bounded attempt count, then marked failed. Permanent failures are not retried. (Open question 4.)
- A run in which every channel failed is recorded as failed even though the digest was persisted.
- Records are listed in Settings so the owner can see the last result per channel and recent history.

## Settings section

A "Scheduled digest" section in the existing Settings dialog:

- Edits the schedule and the non-secret channel fields.
- Accepts channel secrets through the same write-only pattern as provider keys: the form shows configured or not configured, never the value.
- Shows the last result for each channel, the next due time, and the last-checked time. When no invocation has occurred recently, it shows a clear notice that the operating-system task may not be installed, with a pointer to the setup instructions.
- Provides **Send test**: sends a clearly labeled test message to the chosen channel, using the most recent digest or a fixed sample, without consuming that day's scheduled delivery. A test is recorded as a test.
- New backend routes follow existing Settings conventions: owner token when configured, loopback-only credential writes, and entries in the OpenAPI contract that generates the frontend client.

## Failure behavior

- **Machine off at the scheduled time:** see the catch-up rule above.
- **LLM unreadable or not configured:** the run records a failure with that reason; nothing is sent.
- **Partial source failure:** same partial-results rules as interactive digests; the delivered message states which sources failed.
- **No eligible results or all sources failed:** nothing is sent as a normal digest; the outcome is recorded.
- **SMTP, WeCom, or Twilio unavailable:** that channel is retried within bounds; other channels are unaffected.
- **Scheduled-run command crashes:** the active-run guard must not block later invocations indefinitely.
- **Notifying the owner of failures:** out of scope; failures are visible in Settings and in the operating-system task history. (Open question 6.)

## Acceptance scenarios

1. A schedule is set to 08:00 Asia/Shanghai with email and WeCom enabled. The task fires at 08:00, 08:15, and later. Exactly one digest is generated and persisted, one email with the full digest and one WeCom message are sent, and two delivery records show success.
2. SMTP is down. The WeCom message is sent; the email record shows a retryable failure and is retried on a later invocation the same day without regenerating the digest or resending to WeCom.
3. Two invocations overlap. Only one performs work; no channel receives a second copy.
4. The machine was off until 09:40 the same day. The first invocation after wake delivers that day's digest once. If it stayed off until the next day, that earlier day is recorded as missed and nothing is sent late.
5. A digest with 12 items and long Chinese summaries is rendered for WeCom. The message is at most the byte cap, contains whole items only, and states how many were omitted.
6. A source's content contains HTML and Markdown control characters. Email and WeCom output show it as literal text.
7. The WhatsApp template is not configured. The channel shows not ready, is skipped, and the other channels are unaffected.
8. The owner changes the time in Settings. The next invocation uses the new time. Sending a test does not prevent that day's scheduled delivery.
9. A saved SMTP password cannot be decrypted. The email channel reports `unreadable` and sends nothing; other channels still send.
10. No secret value appears in any API response, log line, delivery record, or error shown in the UI.
11. No invocation has happened for 24 hours. Settings shows that the operating-system task may not be running.
12. A scheduled digest opens in history and accepts follow-ups like any other digest.

## Test strategy to plan for

Strict TDD is plausible for the decision logic: the due-time rule across timezones and DST, catch-up and missed-day handling, delivery idempotency keys, active-run guard, byte-bounded truncation, escaping, result classification and retry bounds, and schedule validation. Channel transports are tested against fake SMTP and fake HTTP servers; real-provider checks are opt-in and clearly marked live. Frontend behavior is covered by component tests. The visual layout, the real operating-system task, and Twilio template approval are verification, not TDD. The plan should state `TDD suitable: partial` and name the slices.

## Open questions for grilling

1. **Active-run guard.** A SQLite lock row with a heartbeat or expiry, an OS-level lock file, or the delivery record itself? How does a crashed run release it?
2. **Catch-up rule.** Is "same local date only" right, or should a run delivered late the next morning be allowed, perhaps with a note? What if the machine is on only in the evening?
3. **Time handling.** Behavior for nonexistent or repeated local times at DST changes, and for a timezone change between invocations.
4. **Retry and limits.** Attempt count, spacing across 15-minute ticks, per-channel rate limits (SMTP daily caps, Twilio and WeCom limits).
5. **Run bounds.** Maximum duration, and whether a scheduled digest uses the same item counts and limits as an interactive one.
6. **Failure visibility.** Is Settings plus OS task history enough, or should a failed run notify the owner on a working channel? How to avoid a failure notice that depends on the failed channel?
7. **Source selection.** Does the schedule keep its own sources and topics, or always follow the owner's current source profiles? What happens when a profile later changes?
8. **Credential names.** The exact new credential names and the secret versus non-secret field split for each channel, and how credential health records channel results.
9. **Recipients.** Exactly one recipient per channel, or several? Several raises consent and abuse questions the single-owner scope currently avoids.
10. **Content policy.** Full summaries versus titles and links in WeCom and WhatsApp, and whether any source's terms restrict redistributing content in outbound messages.
11. **Twilio template.** Exact template text and variable limits, expected approval time, and how scheduled sends behave until it is approved.
12. **Scheduled tag.** How a digest is marked as scheduled in storage and in the UI without breaking existing `dN:rN` references or history search.
13. **Setup instructions.** Where the OS-task setup lives (README, a generated command from Settings, or both), and whether Settings can detect a missing task beyond the last-checked time.
14. **Command surface.** The `scheduled-run` flags (database path, dry run, forced run) and exit codes.
15. **Platforms.** Windows Task Scheduler is the primary target; how far cron and launchd support goes in the first version.

## Future hosted version

Not part of this version. Recorded so the local work does not preclude it and so the decision is not lost.

Reuse: the delivery interface, per-channel renderers, delivery records, schedule model, and credential handling are intended to carry over unchanged. Only the 15-minute operating-system tick would be replaced by an in-service scheduler.

Discussed hosted shape (2026-12-06 to 2026-12-19), all still to be grilled and written up as separate specs and ADRs if pursued:

- The whole app, not just the scheduler, on Railway: a single owner-only instance with the scheduler inside the FastAPI lifecycle, so there is one database and no digest sync. The local machine becomes a development environment (`--fake`, tests).
- Railway Postgres on the private network (no public endpoint) instead of SQLite. This is a separate, larger milestone: the nine raw-`sqlite3` modules, PRAGMA-based migrations, test fixtures, and fake mode would move to a Postgres-backed repository layer with Alembic migrations, and tests and local development would then need Postgres. Supabase was considered and set aside because it adds a public Data API to lock down, a second provider, and cross-network latency, and the app uses none of its extras.
- The frontend on Vercel as a public static bundle, with the API behind Cloudflare Access plus the owner token across sibling subdomains with credentialed CORS, or a Vercel rewrite after checking long SSE streams through it. Preview deployments must not reach the production API.
- Prerequisites from ADR-0014 decision 6 that do not exist today and would be required before any exposure: throttling of failed authentication, bounded request bodies, and bounded concurrent paid operations. Also a CSP and a review of Markdown and HTML rendering, the Fernet key held as a platform secret, and tested backups.
- Repository hygiene for deploy-on-push: CI with a Postgres service, protected `main`, secret scanning with push protection, Dependabot, no secrets in workflows triggered by forks.
- A WhatsApp "read more" link would require an unauthenticated, unguessable, read-only share page, exempt from the access layer.

Signals that would justify revisiting hosting: scheduled digests are read regularly, the owner's machine is often off at the scheduled time, or reading and following up from a phone becomes a real need.
