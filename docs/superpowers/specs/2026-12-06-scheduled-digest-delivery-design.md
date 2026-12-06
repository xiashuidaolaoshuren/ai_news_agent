# Scheduled digest delivery through a remote worker

Status: draft; not implemented; not yet grilled
Date: 2026-12-06
Review: pending a grilling session on the open questions below.
Vocabulary: [CONTEXT.md](../../../CONTEXT.md). New terms introduced here (**Delivery worker**, **Digest schedule**, **Delivery channel**, **Delivery record**, **Share link**, **Server-made digest**, **Digest sync**) are proposed and must be added to CONTEXT.md once agreed.
Decision: an ADR (proposed number 0017, "Remote scheduled delivery worker and pull-sync") is to be written after review.
Related: [ADR-0013](../../adr/0013-global-source-profiles.md), [ADR-0014](../../adr/0014-owner-access-and-credential-boundary.md), [Settings and credentials](2026-10-20-settings-and-credentials-design.md), [Historical digest search](2026-08-28-milestone-8a1-web-api-and-sessions-design.md).

## Goal and status

Let the owner receive a digest automatically every day through email, WeChat, and WhatsApp, without opening the app. The scheduler and everything it needs to produce and deliver a digest run on an always-on server (Railway is the intended host). The interactive product (browser UI, sessions, chat follow-ups, research, history search, Settings) stays on the owner's machine. Digests produced by the server are pulled into the local database so local history search and follow-ups can use them.

This document records proposed behavior. It is a design specification, not an implementation plan. It does not claim that any worker, delivery, schedule, or sync capability exists today. Numerical limits and engineering details marked as open still require grilling and implementation planning.

## Findings from the current implementation

Inspected on 2026-12-06:

- [`graph/workflow.py`](../../../src/ai_news_agent/graph/workflow.py) runs the digest pipeline (parse, collect, rank, summarize, persist, render) and imports only connectors, models, storage, and source settings. It does not depend on FastAPI, sessions, or the frontend. The same package can therefore run on a server without the interactive stack.
- [`cli.py`](../../../src/ai_news_agent/cli.py) `digest` already composes the pieces a worker needs: `DigestStore`, `SourceSettingsService`, `CredentialsProvider`, `build_connectors`, `build_chat_model`, then `run_digest`, and it records credential health afterward.
- [`rendering.py`](../../../src/ai_news_agent/rendering.py) provides Markdown and plain-text digest renderers, including editorial Juya output. No HTML renderer, no length-bounded renderer, and no per-channel formatting exists.
- [`CredentialsProvider`](../../../src/ai_news_agent/credentials.py) stores encrypted overrides in SQLite with an `unreadable` state, and falls back to environment variables when no override exists. ADR-0014 forbids treating an unreadable override as unset.
- [`api/app.py`](../../../src/ai_news_agent/api/app.py) owns a FastAPI `_lifespan`. Remote mode requires `AI_NEWS_AGENT_ACCESS_TOKEN`; every `/api/v1` route except `/health` requires it.
- `AI_NEWS_AGENT_DATABASE_PATH` is documented in `.env.example` as "may be wired in future milestones". Deployment to a volume path requires it to be real.
- Nothing in the codebase sends email or chat messages, runs on a schedule, or exports digests for another database.

## Scope

In scope for the first version:

- A **delivery worker**: a separately started process of the same package that runs the scheduler, generates digests, and delivers them.
- Three **delivery channels**: email (SMTP), WeChat through a WeCom group bot webhook, and WhatsApp through Twilio with a pre-approved template.
- One **digest schedule** for the single owner: time of day, timezone, source selection, enabled channels, and recipients.
- A **share link** page so a short chat message can point to the full digest.
- **Digest sync**: the local app pulls server-made digests into its own database.
- A local Settings panel that edits the server's schedule through the local backend.

Out of scope for the first version:

- Multiple users, per-user schedules, subscriptions by visitors, or unsubscribing by link. The product remains single-owner (ADR-0014).
- Personal WeChat automation through unofficial libraries.
- WhatsApp free-form messaging outside an approved template.
- Pushing locally made digests to the server. Sync is server to local only.
- Running chat, follow-ups, research, or Settings on the server.
- Replacing SQLite with a shared database.
- Interactive replies from a channel (for example, answering a question over WhatsApp).
- Telegram or other channels, though the channel interface must not preclude them.

## Architecture

```text
Railway (always on)                              Owner's machine
-------------------                              ----------------
Scheduler -> digest pipeline -> SQLite (volume)   Vue UI -> local service -> local SQLite
                |                  ^                          |
                v                  |                          | Settings: schedule
        Delivery channels     Worker API  <------ proxy ------+ Sync: pull digests
        (email/WeCom/Twilio)  (config, export, share, test)
```

The worker is the same Python package started with a different command. It mounts a worker API and the scheduler. It does not mount the sessions, research, history, or settings routers, and it does not need the encryption key file because it reads provider credentials from environment variables.

### Ownership of data

- The server owns scheduled digests, the schedule, delivery records, and share links.
- The local database owns sessions, research records, source profiles used for interactive digests, and imported copies of server-made digests.
- Server-made digests are never edited locally. A local copy is a read-only import for history, search, and follow-ups.

## Delivery worker

- Started with a new command (proposed `ai-news-agent worker`). Refuses to start without `AI_NEWS_AGENT_ACCESS_TOKEN` (the remote-mode rule from ADR-0014 applies).
- Starts the scheduler and the worker API in one process so both use the same SQLite file on the attached volume.
- Starts when no LLM key is configured, as ADR-0014 requires; a scheduled run that needs one records a failure instead of crashing the process.
- A scheduled run builds the same request a local digest would: the schedule's source selection, then the stored source profiles for any source it does not override. Server source profiles are stored on the server; they are separate from local source profiles.
- A scheduled run uses the same pipeline as `digest`. Delivery occurs after the digest is persisted. A delivery failure never deletes or alters the persisted digest.
- Scheduled runs share the existing limits on concurrent paid operations. At most one scheduled run is active per schedule.

## Digest schedule

One schedule record, versioned, stored in the server database:

- enabled flag
- time of day and IANA timezone (the schedule fires once per local calendar day)
- source selection and optional topics, or "use the server's source profiles"
- enabled channels and, per channel, the non-secret recipient fields (for example email addresses, the Twilio destination number)
- output language and item-count settings follow the existing source-profile and output-language rules

Behavior:

- Changing the schedule takes effect without a redeploy. The scheduler reloads on every accepted change.
- A run that was due while the worker was down is run once at startup if it is still within the same local day. Otherwise it is skipped and recorded as missed. (Open question 3.)
- "Send test" runs the delivery path to the enabled channels now with the most recent server-made digest, or generates one if none exists, and is recorded like a scheduled delivery but marked as a test.

## Delivery channels

All channels implement one interface: given a rendered message and a recipient, send it and return a result that distinguishes success, retryable failure, and permanent failure. Each channel has its own renderer; none reuses the web UI's presentation.

| Channel | Transport | Message | Constraint that shapes the design |
|---|---|---|---|
| Email | SMTP over TLS | Full digest as HTML with a plain-text alternative | None beyond provider sending limits |
| WeChat | WeCom group bot webhook | Compact Markdown: top headlines with links, plus a share link | WeCom Markdown messages have a size cap (about 4096 bytes); count bytes, not characters, because Chinese text is multi-byte |
| WhatsApp | Twilio WhatsApp API | Approved template with variables: date, short summary, share link | Business-initiated messages outside the 24-hour window must use a pre-approved template; template variable length is limited |

Rules:

- Channels are independent. One failing channel does not block or delay another, and a retry targets only the failed channel.
- A compact renderer truncates by whole items, never mid-item or mid-link, and states how many items were omitted.
- Source content is untrusted. It must be escaped for each channel's format (HTML for email, Markdown for WeCom) so a source cannot inject markup or links that the renderer did not produce.
- Channel secrets (SMTP password, WeCom webhook URL, Twilio account SID and auth token) are provider credentials. They are held as server environment variables, never returned by any API, never written to logs, and never pushed from the local app. The local app learns only whether each channel is configured.
- The WeCom webhook URL contains its key and is treated as a secret.
- Personal WeChat is not a channel. A WeCom group can be viewed in personal WeChat through WeCom's own linking.

## Delivery records and idempotency

- A **delivery record** is stored per (schedule, local date, channel, test-or-scheduled). It holds status, attempt count, timestamps, a provider message identifier when given, and a redacted error summary.
- A scheduled delivery for a given (schedule, local date, channel) is sent at most once successfully. A duplicate trigger (double start, retry, catch-up) finds the existing record and does not resend.
- Retryable failures are retried a bounded number of times with backoff; permanent failures are not retried and are surfaced to the owner. (Limits are open question 5.)
- Records are queryable through the worker API so the local Settings panel can show the last result for each channel.

## Share link

- Each server-made digest may have a **share link**: an unguessable random token that opens a read-only page of that digest without the owner token.
- The page shows only that digest. It exposes no sessions, settings, other digests, or credentials, accepts no input, and sends no external requests that identify the visitor beyond what the digest's own links do.
- Tokens are not derived from digest ids. A token can be revoked, and optionally expires. (Expiry policy is open question 6.)
- Share links are used only to keep chat-channel messages short. Email carries the full digest and does not depend on the link.

## Worker API

All routes except health and the share page require the owner access token (ADR-0014). Proposed surface, subject to planning:

- `GET /health`: unauthenticated; used by Railway health checks.
- `GET/PUT /worker/schedule`: read and replace the schedule; `PUT` is validated and versioned.
- `GET /worker/status`: configured channels (booleans only), next run time, and the latest delivery record for each channel.
- `POST /worker/test-send`: run the delivery path now.
- `GET /worker/export/digests?since=<cursor>`: server-made digests after a cursor, in a documented JSON shape.
- `GET /share/<token>`: the unauthenticated, read-only share page.

The worker API is separate from the local `/api/v1` contract. It must be added to the OpenAPI source of truth with its own generated client or equivalent so the local backend does not hand-write requests.

## Local side

### Server connection

- The local backend stores the worker's base URL and its owner token as one provider credential, encrypted, with the same `unreadable` semantics as other credentials (ADR-0014). The browser never holds the worker's owner token.
- The remote worker URL must be HTTPS unless the owner explicitly allows another destination, consistent with the endpoint rules for LLM base URLs.

### Settings panel

A "Server schedule" section in Settings that edits the schedule, shows which channels the server reports as configured, shows the latest delivery status for each channel, and offers **Send test**. The browser calls new local routes; the local backend forwards to the worker. Local routes require the existing local access rules. Failure to reach the worker is shown as such and does not alter the form's unsaved content.

### Digest sync

- A local `sync` operation (CLI command, a History action, and optionally on service start) calls the export endpoint with a stored cursor and imports new digests.
- A digest is imported at most once. It is identified by a stable server-side identity stored with the local copy; the server's numeric ids are not reused locally, so existing `dN:rN` tokens and display ranks stay valid.
- Imported digests keep their original generation time and are marked **server-made** so the UI can distinguish them. They appear in history and search like any other digest and are persist-only for follow-ups: opening one makes no live source calls (consistent with the existing history contract).
- Sync is idempotent and resumable. A failed or partial sync leaves no half-imported digest.
- Sync never deletes local data and never writes to the server.

## Security and abuse

- Worker routes require the owner token; failed attempts are throttled, request bodies are bounded, and concurrent paid operations are bounded (ADR-0014 decision 6 applies to the worker's deployment).
- The share page and `/health` are the only unauthenticated routes. They need their own rate limits.
- Redacted errors only: SMTP, webhook, and Twilio errors must not echo credentials or full recipient addresses into API responses or logs.
- The export response contains digest content, not credentials, schedule secrets, or delivery provider responses.
- A compromised worker token can read digests and change the schedule but cannot read channel secrets, because they are never exposed through the API.

## Failure and operational behavior

- **Worker down at the scheduled time:** see catch-up rule above.
- **LLM unavailable or unreadable:** the run is recorded as failed. Whether to deliver an apology/notice to channels is open question 4.
- **Partial source failure:** same partial-results rules as interactive digests; the delivered message states which sources failed.
- **All sources fail or no eligible results:** no digest is sent as if it were normal; the empty outcome is recorded and, per open question 4, optionally reported.
- **Volume loss or restore:** the server database is the only copy of server-made digests until synced; sync cadence therefore also acts as a backup. Backup of the volume is out of scope.
- **Region and egress:** some sources (notably Bilibili) may block datacenter IPs. A scheduled run reports a per-source failure rather than failing the whole digest.

## Acceptance scenarios

1. The schedule is set to 08:00 Asia/Shanghai with email and WeCom enabled. At 08:00 local time one digest is generated and persisted, one email with the full digest is sent, and one WeCom message with the compact digest and a share link is sent. Two delivery records show success.
2. SMTP is down. The WeCom message is still sent; the email record shows a retryable failure and is retried within bounds without regenerating the digest or resending to WeCom.
3. The worker process starts twice in the same minute, or restarts after a successful send. No channel receives a second copy for that local date.
4. A digest with 12 items and long Chinese summaries is rendered for WeCom. The message is at most the byte cap, contains whole items only, and states how many were omitted.
5. A source's content contains HTML and Markdown control characters. Email and WeCom output show it as literal text.
6. The owner changes the time in local Settings. The worker's next run time changes without a redeploy, and a stale version cannot overwrite a newer one.
7. The owner runs sync after three scheduled days. Three digests appear in local history, tagged server-made; running sync again imports nothing; history search finds them without any live network call.
8. A visitor opens a share link, then the same path with one character changed. The first shows the digest; the second shows nothing about the digest or the worker.
9. The local app stores the worker token under an encryption key that is later lost. The Settings panel reports the server connection as unreadable and blocks use of it until restored, replaced, or deleted; it does not fall back to anything else.
10. `GET /worker/status` and every response containing channel configuration never contain a secret value.

## Test strategy to plan for

Strict TDD is plausible for the decision logic: schedule next-run and catch-up rules, idempotency keys, byte-bounded truncation, escaping, delivery result classification, export cursor and import idempotency. Channel transports are tested against fake SMTP and HTTP servers; real-provider tests are opt-in and clearly marked live. Frontend panel behavior is covered by component tests. Visual layout and live provider approval flows are verification, not TDD. The plan should state `TDD suitable: partial` and name the slices.

## Open questions for grilling

1. **Scheduler and process model.** One process with APScheduler, or Railway cron invoking a one-shot command plus a separate web service? How is single-instance enforced if Railway ever runs two replicas? Is SQLite on a volume acceptable for a process that is both writer and web server?
2. **Server source profiles.** Does the server keep its own source profiles, receive a snapshot from local at push time, or take them from the schedule alone? What happens when local and server profiles diverge?
3. **Missed-run policy.** Catch-up once on startup, skip, or deliver late with a note? How is "within the same local day" defined across DST and timezone changes?
4. **Failure notices.** Should the owner be notified through any channel when a scheduled run fails or yields nothing? Which channel, and how to avoid a notice loop when the failing channel is the notification path?
5. **Retry and rate limits.** Attempt counts, backoff, and per-channel limits (SMTP daily limits, Twilio and WeCom rate limits).
6. **Share links.** Expiry, revocation UI, whether a digest's share link survives sync/export, and whether the page needs a robots/no-index policy.
7. **Export contract.** Cursor semantics (id, timestamp, or opaque), page size, handling of digests edited or deleted on the server, and schema versioning between server and local versions that may be deployed at different times.
8. **Identity on import.** The exact stable identity stored with imported digests, and how it interacts with the existing `dN:rN` tokens, related coverage, and history search.
9. **Credential boundary.** Is "channel secrets only in Railway Variables" acceptable ergonomically, or should some be settable through the worker API? If settable, what encryption key does the server use and how does it survive redeploys?
10. **Twilio template.** Exact template text and variable constraints, how long approval takes, and what happens to scheduled sends while no template is approved (the sandbox is not suitable for the stated use).
11. **Recipient model.** Multiple recipients per channel, or exactly one? Multiple recipients raises consent, unsubscribe, and abuse questions that the single-owner scope currently avoids.
12. **Content policy.** Should chat and WhatsApp messages include summaries of items, or only titles and links? Do any source licenses or the Zhihu terms restrict redistribution of content in outbound messages?
13. **Deployment shape.** Region choice, volume sizing, health-check path, resource limits, how migrations run on startup, and how local and server versions are kept compatible.
14. **Local sync trigger.** Manual only, on service start, or periodic while the local service runs?
15. **Observability.** What the owner can see about worker health from local Settings, and where worker logs go.

## Implementation planning still required

- Decide the open questions above and record the decisions in the ADR.
- Define the worker entrypoint, configuration source, and the database path override.
- Define the schedule, delivery-record, share-link, and import-identity storage schemas and migrations.
- Define the export JSON schema and the worker API's OpenAPI contract and generated client.
- Specify each channel's renderer, escaping, and limits, and a fake transport for tests.
- Specify the local credential, proxy routes, Settings panel, and sync entry points.
- Produce a type-1 plan with `TDD suitable` per slice, then type-2 plans per subtask.
