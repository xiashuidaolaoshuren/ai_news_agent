# Scheduled digest delivery v2 — Reliable local delivery

Status: Approved (design); implementation not started  
Date: 2026-12-30 (approved 2026-12-31)  
Extends: [Scheduled digest delivery v1](2026-12-06-scheduled-digest-delivery-design.md) and [ADR-0017 — Local scheduled digest delivery through an OS-triggered check](../../adr/0017-local-scheduled-digest-delivery.md)  
Related: [Owner access and credential boundary](../../adr/0014-owner-access-and-credential-boundary.md), [project vocabulary](../../../GLOSSARY.md#scheduled-delivery), [v1 implementation plan](../plans/2026-12-20-scheduled-digest-delivery-plan.md)

## Intent and observable success

The owner configures one daily AI news digest, confirms a destination, installs Windows automation, and closes the application. With the browser and FastAPI stopped, an available signed-in PC starts processing at the configured time. If the PC was unavailable, the first eligible check later that same day catches up. The owner can tell whether Windows automation is working, what happened to the latest digest, and what to do if a channel failed.

**The scheduled time means when processing should start.** It is neither a promise that Windows will start a process at an exact second nor a guarantee of inbox receipt. The strongest successful delivery outcome the app reports is **Accepted by provider**.

This is a follow-up to v1, not a replacement for its design or a task plan. V1 governs behavior not explicitly changed here. Its pending live verification remains necessary.

## Why change v1

- The [Windows setup script](../../../src/ai_news_agent/scheduling/setup_script.py) requests checks at quarter-hour intervals anchored to midnight. With matching Windows and schedule timezones, 08:07 normally waits until 08:15. At 23:55 the previous regular check is 23:45 and the next is midnight, when [the date is no longer eligible](../../../src/ai_news_agent/scheduling/timing.py). This is a gap identified by inspection, not a claim of live reproduction.
- A machine that comes back after the scheduled time relies on Windows missed-start behavior or the next periodic check. A login check would help owners who use a laptop for only a short time.
- A successful dry run shows what the application would do, not whether Windows is configured to invoke it. A recent manual check can also obscure a broken background task if the app only shows one check timestamp.
- A laptop may be signed in before its network is usable. Spending both generation attempts while conclusively offline can lose a day's digest without doing useful work.

[HK Job Radar's one-shot runner and catch-up logic](https://github.com/prui0474/hk-job-radar/blob/2fff725692bb7a9bfefc76625f719c06e05d0130/src/hk_job_radar/pipeline.py#L409-L486) and [setup diagnostics](https://github.com/prui0474/hk-job-radar/blob/2fff725692bb7a9bfefc76625f719c06e05d0130/src/hk_job_radar/doctor.py#L774-L803) inform this design. We need the recovery and diagnostic behavior, not a resident scheduler or a rule that sends early after a long shutdown.

## Scope and decision status

### Agreed baseline inherited from v1

- One owner, one daily digest schedule, one confirmed destination per supported channel. The saved IANA timezone, not the Windows timezone, determines the scheduled date.
- Windows requests execution of a stateless CLI against an existing absolute database path. SQLite owns eligibility, saved digests and delivery records. Windows never decides what to send.
- The owner inspects and runs the setup script. The application never installs or repairs tasks silently. No elevation, wake timers or pre-sign-in execution.
- Same-day catch-up only. A new schedule never creates retroactive work. An existing invocation may finish after midnight. No automatic or manual resend when provider acceptance is uncertain.
- Keep v1 source selection, freshness, rendering, credential rules, fixed-sample confirmation, delivery channels, scheduled history and conversation isolation. A scheduled digest does not create a browser Session or change manual follow-up context.

### Agreed v2 decisions and assumptions

Approved by the owner on 2026-12-31. Each row is an agreed default; where it names something to verify, such as the UTC trigger representation, the design is approved but the Windows behavior it relies on must still pass the release gates below.

| Decision | Default and consequence |
|---|---|
| Execution opportunities | Add a time-aligned trigger and an owner-login trigger to the existing 15-minute recovery checks. Use one recognized task and one runner. |
| Login delay | Wait 60 seconds after sign-in for user services and networking. A login is never permission to send early. |
| Timezone coverage | Derive UTC trigger times from 400 upcoming local dates. Verify actual Windows behavior before accepting this strategy. Additional no-work checks are acceptable. |
| Schedule edits | Save immediately. Require an owner-approved task update only when installed coverage or other required settings no longer match. Disclose degraded coverage in the meantime. |
| Offline handling | Defer network-dependent work without consuming attempts only when an inexpensive local signal positively indicates offline status. |
| Verification | Add a read-only Schedule Doctor. Require a recent matching background observation for Ready; retain the 45-minute freshness threshold. |
| Manual recovery | Allow the owner to request the normal due-work check from Settings. No force-send, early generation or retry override. |
| Platform target | Windows 10 and 11, subject to the live verification gates below. |

### Delegated choices

The builder may choose the Windows inspection API, internal module boundaries, storage layout, migration mechanics, bounded connectivity signal, asynchronous process supervision and UI layout. These choices must preserve the observable contracts below. A persistent worker, automatic task mutation, narrower schedule-time support, or weaker delivery safety would change the design and require review.

### Exclusions and anti-goals

Out of scope: hosting, Linux/macOS automation, multiple daily editions, multiple recipients, continuous collection, breaking-news alerts, inbound messages and new delivery providers. A powered-off computer cannot deliver; history is not backfilled with obsolete digests.

A technically working solution is **unacceptable** if it requires an open browser or resident app, wakes a sleeping PC, sends before the chosen time, hides a missed date by changing midnight semantics, resends to a successful or uncertain destination, treats a downloaded script as an installation, or reports verified automation based only on foreground activity.

## Scheduling and recovery contract

### One runner, multiple triggers

The canonical entry point remains `ai-news-agent scheduled-run --db-path <absolute-path>`. All trigger types use the same executable, working directory, database, nonblocking OS-managed lock and [scheduled runner](../../../src/ai_news_agent/scheduling/runner.py). Manual execution uses the same rules. An execution request is never itself permission to generate or submit.

| Trigger | When | Responsibility |
|---|---|---|
| Scheduled | Configured daily due instant | Provide an execution opportunity at the requested minute, including 23:59. |
| Periodic | Every 15 minutes | Catch up, process eligible retries, reconcile interrupted work, record missed dates and observe background execution. |
| Login | Current owner's sign-in plus the agreed 60-second delay | Evaluate outstanding work promptly after startup. Unlocking does not create another obligation. |

Keep interactive limited execution while signed in, including while locked. Enable missed-start recovery and battery operation. Do not stop on a battery transition. Never wake the PC. Windows ignores overlapping task instances; the application lock also covers competing CLI and UI requests. Each invocation has a 30-minute overall limit. A competing request does not spend attempts or queue a duplicate send.

After sleep, rely initially on normal missed-start recovery and the periodic check. A separate wake-event trigger is not part of this design. Verify recovery latency on Windows rather than promising an immediate wake event.

### Due dates and timezone coverage

The [existing timing engine](../../../src/ai_news_agent/scheduling/timing.py) supplies each effective due instant. Accept every valid minute without rounding. For a spring-forward gap use the first valid instant after the gap. For a repeated fall-back time use the first occurrence. Once due, that date remains eligible until completed, exhausted, superseded or expired. Travel does not silently change the saved timezone.

**Agreed Windows representation:** calculate effective due instants for the next 400 local dates, including the current date when applicable. Derive the distinct UTC times of day and register recurring UTC-anchored triggers covering them. Compare the resulting Windows trigger behavior against the expected UTC instants, not the display strings or only the next Windows check. A seasonal trigger firing on the wrong side of a transition merely requests an ordinary eligibility check. It cannot cause early or duplicate work.

The horizon is a verification window, not a permanent guarantee against rule changes. Recalculate coverage during setup, schedule preview and verification, including after a Windows timezone or timezone-data change. Unknown coverage is not a pass. If Windows cannot reliably preserve this representation, return the trigger strategy for review before release; do not silently round times, mutate tasks in the background or permit next-day catch-up.

**Near midnight:** a 23:55 invocation admitted before midnight may persist and complete permitted initial delivery after midnight under its original scheduled date. If Windows first starts the process at 00:01, yesterday is missed. No new retry starts for yesterday. Warn when the configured time leaves less than one recovery interval before midnight. If no installed trigger covers the due time and no periodic check remains before midnight, explicitly show **Schedule not fully covered**.

### Activation and edits

- Enabling a schedule takes effect at the next future due instant. Time or timezone edits do not manufacture a backdated obligation. Preserve an existing owed date at its original instant only when v1's edit rules still consider it owed today. A completed date never becomes eligible again.
- Preview the next due instant and installation implications before saving. Persist the application schedule independently of Windows registration. A stale trigger evaluates the newly saved schedule; it never overrides it.
- Compare actual trigger coverage with the saved schedule. Offer an updated inspectable script when required, keeping the recovery checks available. Do not require reinstalling for source, topic, language or destination changes alone.
- Disabling stops new scheduled generation and submissions. Reconciliation of interrupted work remains safe and does not authorize sending. Re-enabling does not revive obligations cancelled by disabling.

### Availability examples

For a schedule already active at 08:00 in its saved timezone:

| Situation | Expected behavior |
|---|---|
| Login at 06:30 after an overnight shutdown | Check and wait; do not generate early. |
| Login at 10:23 | Request a check after the login delay. Catch up if today remains outstanding. |
| Normal wake at 14:00 | Catch up on the first eligible missed-start or periodic check. |
| Computer unavailable for three dates | Record expired obligations as missed. Process only today's eligible work. |
| Digest already saved before restart | Reuse that digest. Evaluate remaining eligible channels only. |

Collect using the normal source freshness windows at actual collection time. Preserve the scheduled date and actual collection time separately.

## Execution blockers and delivery safety

A blocker describes a check that could not start meaningful work. It does not complete a date or grant additional attempts. Reevaluate at the next eligible check until the condition clears, the obligation is superseded or the date expires. Preserve attempts already consumed.

| Condition | Outcome | Budget effect |
|---|---|---|
| Lock busy, disabled, not due or terminal date | No new generation | None |
| Positively offline before network work begins | Waiting for network | No generation or submission attempt for deferred work |
| Missing or unreadable generation credentials | Configuration blocked; show corrective action | No generation attempt started |
| Collection fails entirely, or some sources fail and none yield usable content | Transient generation failure | Consume one started attempt |
| Worker crashes, times out or fails during summarization | Generation failure; reconcile persisted state first | Consume one started attempt, never regenerate a usable saved digest |
| All sources succeed with no matches | No eligible results | Finish quietly for that date |
| Usable results with failed sources | Persist a partial digest identifying the failures | Generation complete |

The network signal must be bounded, local and independent of any single website. Unknown connectivity permits ordinary bounded execution. Do not send diagnostic data to external services. An offline check must still reconcile interrupted work and account for expired dates. Connectivity loss after a submission begins is not grounds to treat that submission as unattempted.

**Generation:** at most two meaningful attempts per date. Manual requests draw from the same budget. Persist once before dispatch. Failure of a delivery channel never invalidates a saved digest.

**Delivery:** retain [v1 per-channel records and recovery](2026-12-06-scheduled-digest-delivery-design.md#delivery-records-idempotency-and-recovery). Retry only definite temporary rejections, at most three submissions per scheduled date and channel, waiting at least 15 minutes and then 60 minutes, or longer if requested by the provider. Permanent rejection is terminal. When acceptance cannot be ruled out, record **Unknown** and permit neither automatic nor manual resend. Reconcile interrupted submissions before further delivery.

For example, if email is accepted, WeCom temporarily rejects and WhatsApp is uncertain, only WeCom may be retried. A destination change cancels that channel's pending same-day retry for both destinations. Recheck eligibility immediately before submission. New or changed destinations still require an accepted fixed sample and **I received the test**. A channel-specific credential problem does not prevent other eligible channels from continuing.

## Schedule Doctor and readiness

### What verification establishes

**Verify setup** inspects the current local installation without installing, repairing, invoking or disabling a task. It does not collect content, contact providers, take the execution lock, submit messages, update check timestamps or consume attempts. Never execute an action read from an inspected task.

| Diagnostic group | Required observations |
|---|---|
| Platform and registration | Supported Windows environment; schedule enabled; expected task exists, is recognized, enabled and belongs to the expected principal. |
| Action | Expected executable exists; action, arguments, working directory and existing database match trusted application configuration. |
| Triggers | Scheduled coverage, 15-minute recovery interval and owner-login recovery match. Report next Windows execution when observable. |
| Execution settings | Limited interactive account, missed-start recovery, battery behavior, no wake timers, overlap policy and runtime bound. |
| Background evidence | Last real check associated with the matching automation configuration and its age. |
| Generation and push | Locally observable configuration availability, confirmed active destinations, unresolved blockers and channel outcomes. |

Each result has a stable diagnostic code, `pass`, `warning`, `fail`, `unknown` or `not_applicable`, an observation time, a redacted summary and a corrective action when useful. Permission errors are **unknown**, not proof of absence. Foreground credential readability is not proof of background access. Verification cannot guarantee future network availability, provider acceptance or receipt.

### Overall readiness

Use the first applicable state. Readiness describes automation for push, not the result of the last message.

| State | Condition and owner action |
|---|---|
| **Disabled** | Schedule intentionally off. Enable it to resume future work. |
| **Setup required** | Registration is missing, unrelated, disabled or unusable; an essential prerequisite is known absent; or there is no eligible confirmed destination. Offer the specific setup action. |
| **Attention needed** | Required checks are unknown, coverage is incomplete, settings differ, an unresolved blocker exists, background evidence is stale, or first execution is overdue. Show the reason and remedy. |
| **Awaiting first check** | Installation matches but no corresponding unattended execution has yet been observed within the initial 45-minute window. |
| **Ready** | Matching usable automation, a corresponding unattended check no more than 45 minutes old, at least one active confirmed destination and no known essential blocker. |

Measure the initial window from verified installation or configuration-change evidence, not from each Doctor request. If its age cannot be established, show Attention needed rather than restarting the window. Sleep, shutdown and sign-out may explain a stale observation; do not assert that the task was removed without inspection.

An owner without an active channel may still generate and save scheduled digests. Explain that push is unavailable. An individual channel's historical failure remains visible even when automation is healthy. A successful no-work check may not hide a failed run, pending retry or Unknown submission.

## Settings and owner actions

First-time setup has three stages: **Configure digest** (time, timezone, sources and optional topic), **Configure delivery** (destination, credentials, fixed test and confirmation), and **Enable automation** (review and run script, then verify). Saving settings, confirming receipt and installing automation are separate facts.

Once configured, lead with readiness, daily time and zone, next digest due, next observed Windows execution, last background check, latest scheduled run and independent channel outcomes. Show unavailable observations as unavailable. Keep installation and repair details in an advanced Windows section. Offer a specific remedy for missing tasks, bad paths, outdated coverage, unavailable credentials and missing destinations.

| Action | Contract |
|---|---|
| **Verify setup** | Read-only local diagnostics. Does not prove inbox receipt. |
| **Preview next check** | Read-only advisory preview of generation, remaining delivery work, retry deadlines, known blockers and exhausted budgets. No lock, timestamps, collection or submission. |
| **Run due work now** | Explicitly disclose that real collection, costs and submissions are possible. Request a normal locked check using saved settings. Reevaluate eligibility under the lock. |
| **Send test** | Existing fixed sample only. Never counts as a scheduled run or unattended check. |

Manual execution does nothing early, while disabled, after completion, before a retry deadline or after exhaustion. It may process an eligible retry without regenerating. It cannot resend Accepted or Unknown messages. A busy runner reports **Already running**. Closing the browser after acceptance must not cancel the invocation. There is no force flag.

**Sequencing requirement:** the notice that Windows automation needs updating after a schedule edit, and the **Schedule not fully covered** warning near midnight, must ship in the same slice as the schedule-aligned and login triggers. They cannot be deferred to a later UI slice: once triggers follow the saved time, saving a new time makes the installed trigger stale, and the app would otherwise fall back to the 15-minute checks without telling the owner. The Schedule Doctor, readiness states, delivery-aware preview and **Run due work now** may follow in later slices. Two frontend fixes do not depend on v2 and may land first as a separate change: warning on schedule times between 23:46 and 23:59 under v1's quarter-hour checks, and showing each pending retry's next attempt time (already returned as `next_attempt_at`) in delivery history.

## API and persistence contracts

Extend the existing [Schedule API](../../../src/ai_news_agent/api/routers/schedule.py) under `/api/v1/schedule`. Preserve existing response semantics for existing callers. Detailed diagnostics and operations are local only.

| Method and relative route | Required behavior |
|---|---|
| GET `/status` | Separate background and manual observations, next due and observed next OS execution, readiness, coverage, blockers, last scheduled run and delivery outcomes. Preserve remote redaction. |
| GET `/dry-run` | Extend the [generation preview](../../../src/ai_news_agent/scheduling/preview.py) to describe delivery work separately so a saved digest with an eligible retry is not reported as no work. |
| GET `/doctor` | Return read-only diagnostic results, observation times, readiness and remediation. |
| POST `/run-due` | Request asynchronous normal execution. Accept no caller-specified executable, path, command, destination or eligibility override. |
| GET `/setup-script` | Produce an inspectable installation or update script for the saved configuration. |
| POST `/preview` | Preview the edited next due instant and implications for installed coverage without saving. |

For a manual request, `202 Accepted` means a check was accepted, not that a digest was generated or sent. Provide an execution identifier or equivalent observable result. Return `409 Conflict` for a known active invocation, `403 Forbidden` for unauthorized management and `422 Unprocessable Entity` for invalid local invocation configuration. A lock collision discovered after acceptance must resolve to Already running, not a second execution. Preserve the bounded process lifecycle even if the browser disconnects.

Persist only the additional operational evidence needed: last background and manual check times, background outcome and redacted reason, check duration, unresolved blocker and observation time, and a non-secret identity tying background evidence to the installed configuration. A significant automation change invalidates previous readiness evidence. An ordinary manual CLI invocation must not count as verified automation. Execution origin is diagnostic metadata, never authorization.

Windows is authoritative for installed task state. No database boolean proves installation. Timestamp any cached inspection. Keep existing `last_checked_at` semantics for compatibility; do not infer historical execution origin from it. Existing schedules, records, credentials, confirmations, saved content and consumed attempt budgets survive migration.

## Security, installation and upgrade

- Require loopback and the owner token when configured for diagnostics, real manual execution, setup scripts, detailed repair information and all delivery management. Remote callers receive approved redacted status only.
- Resolve executable, working directory and database from trusted local configuration. Generated task arguments and scripts contain no credentials. Do not expose secret values, webhook keys, raw provider bodies, encryption keys or environment dumps in diagnostics, UI, logs or responses.
- Retain v1 ownership checks. Never infer ownership from the task name alone. Compare the complete trigger set and action, not just a first trigger. An unrelated task is never overwritten. Unknown inspection results are not authorization to replace a task.
- A missing task permits an owner-run installation. An identical task is a no-op. A recognized v1 or mismatched task requires a meaningful diff and explicit confirmation before update. Declining leaves the existing task intact. Provide a documented way to restore the prior recognized configuration without altering delivery data.
- Existing periodic tasks remain usable pending upgrade. Show reduced coverage honestly. An upgrade must not reopen a completed date, reset confirmations, require unchanged credentials to be re-entered or replay an uncertain submission.

## Alternatives considered

| Alternative | Reason not selected |
|---|---|
| Persistent scheduler or FastAPI timer | Requires a resident process or an open backend for unattended work. |
| Daily trigger alone | No regular recovery opportunity for missed execution or channel retries. |
| Poll every minute | Up to 1,440 process starts per day instead of 96 regular checks plus a few targeted triggers. |
| Restrict times to quarter hours or start yesterday's work after midnight | Removes useful choices or changes the existing freshness contract. |
| Send early after a long shutdown | Makes an evening digest arrive in the morning. |
| Automatically install or repair tasks | Removes the owner's opportunity to inspect and approve OS changes. |

## Acceptance scenarios

These scenarios define observable outcomes, not implementation tasks.

| ID | Given / when | Required observation |
|---|---|---|
| A01 | Browser and FastAPI closed; owner signed in, including while locked | Windows can initiate a check and produce the due digest without the app. |
| A02 | Login before or after 08:00, or normal wake after 08:00 | No early generation; first eligible same-day check catches up. No wake timer or pre-login execution. |
| A03 | Three dates pass while powered off | Expired dates recorded as missed; only today's eligible digest can start. |
| A04 | Schedule set to 08:07, 23:55 or 23:59 | Actual registered trigger coverage includes the requested minute. Near-midnight recovery limits are disclosed. |
| A05 | Work admitted before midnight finishes after it; another machine first checks after midnight | Admitted work keeps its original date; no expired work or retry starts on the second machine. |
| A06 | Saved zone differs from Windows; Windows zone changes; spring gap or fall repeat occurs | Effective instants match application rules; no early or duplicate digest. |
| A07 | Login, periodic, scheduled and manual checks collide | One lock owner processes work. No extra generation or submission attempt. |
| A08 | Enable or edit after a selected time; change time while today's digest is already owed | No invented backlog. Preserve only an existing eligible obligation according to v1. Report obsolete or insufficient installed coverage. |
| A09 | Machine conclusively offline at two checks, then online before midnight | No attempts spent on deferrals. Next eligible check processes outstanding work. One unreachable provider alone does not suppress other work. |
| A10 | Generation credentials absent, then repaired; two meaningful generation attempts subsequently fail | No attempt spent before work starts. No third attempt, including through manual execution. |
| A11 | Clean empty result, partial usable result, or source failure without content | Respectively finish quietly, deliver annotated partial content, or consume a transient failure attempt. |
| A12 | Crash after generation persistence or during submission | Reuse saved digest; reconcile uncertain submission to Unknown without blind resend. |
| A13 | Email accepted, WeCom temporarily rejected, WhatsApp uncertain | Only WeCom may retry, respecting waits, provider deadlines, attempt cap and local midnight. |
| A14 | Destination changes before retry | Cancel the affected retry for both destinations; confirmation required for future scheduled delivery. |
| A15 | Task missing, disabled, unrelated, wrong database, moved executable or unsupported inspection | Distinct actionable reason; never Ready. Unknown inspection is not absence. No unsafe replacement. |
| A16 | Download script only, then install, then observe first matching unattended check | Download alone proves nothing. A verified fresh installation can await its first check; matching evidence permits Ready. |
| A17 | No background check for more than 45 minutes; owner previews, verifies or runs manually | Stale warning remains. Repeated verification does not restart the grace period. |
| A18 | No confirmed channel or previous delivery failure followed by a no-work check | No false push readiness without a channel. Prior delivery outcome remains visible. |
| A19 | Owner previews an eligible retry, then requests execution and closes the browser | Preview is read-only. Accepted work continues, rechecking eligibility; no regeneration or force-send. |
| A20 | Upgrade a recognized v1 task; decline, accept and rerun the setup script | Decline leaves it intact; acceptance updates only approved settings; rerun is a no-op. Data and budgets survive. |
| A21 | Remote caller requests diagnostics or manual execution; provider returns a sensitive error | Management denied; no secret or raw provider response exposed. |

## Verification and release gates

**Automated:** use deterministic clocks, IANA timezone fixtures, isolated databases, fake transports and an inspectable Windows boundary. Cover late-night eligibility, timezone transitions, schedule changes, complete trigger comparisons, concurrency, offline classification, retry accounting, crash reconciliation, migrations, API authorization, redaction, frontend readiness and remediation. Reproduce the quarter-hour midnight gap before changing behavior. Preserve existing v1 regression coverage.

**Live Windows:** use an isolated database and explicitly authorized test task. Verify registration and round-trip inspection of UTC triggers on the target Windows versions, actual execution at non-quarter-hour and late-night times, normal wake, sign-in delay, locked and battery operation, closed frontend and backend, overlapping triggers, credential resolution under the task account, paths with spaces and non-ASCII characters, upgrades, restoration and removal. Do not touch unrelated tasks. Fake providers are the default. Real provider submissions require separate authorization and the [v1 live checks](2026-12-06-scheduled-digest-delivery-design.md#to-verify-before-live-release).

**Do not claim release readiness** until the late-night gap is covered by a regression test and live execution, the timezone strategy survives Windows verification, stale or incorrect automation cannot report Ready, manual execution cannot bypass eligibility, and existing duplicate prevention and Unknown handling remain intact.

## Trade-offs and release validation

The principal trade-off accepted by this design is precise triggering versus requiring the owner to update Windows automation after some schedule edits. The UTC trigger representation and coverage horizon, the 60-second sign-in delay, the evidence required for Ready, and which Windows network signals are conclusive enough to defer work are agreed defaults and validation boundaries. They are not claims that Windows behavior has already been verified; the release gates above decide whether they hold.

## Windows trigger spike results (T1)

Verified on 2026-12-31 against an isolated temp database path and throwaway tasks (all unregistered immediately after export; original Windows timezone restored; no unrelated task touched and no collection or delivery executed).

- **Environment:** Microsoft Windows NT 10.0.26300.0 (Windows 11), Windows PowerShell 5.1.26100.10248, standard non-elevated process (`elevated = False`, `SeTimeZonePrivilege` available in user token), host timezone `Pacific Standard Time` (`UTC-08:00`).
- **Gate outcome:** **Passed.** No critical trigger or registration gate failed; proceed with the v2 trigger strategy using the observed Windows XML/PowerShell mechanics below.

| Verification item | Status | Observed Windows behavior |
|---|---|---|
| UTC-anchored daily triggers preserve their UTC instant across a Windows timezone change and export with it | **confirmed** | A daily trigger registered with `StartBoundary = 2026-12-31T15:07:00Z` reported `NextRunTime = 2027-01-01T07:07:00-08:00` and XML `<StartBoundary>2026-12-31T07:07:00-08:00</StartBoundary>` under `Pacific Standard Time`. After a reversible live `Set-TimeZone` switch to `Tokyo Standard Time` (`+09:00`), `NextRunTime` shifted to `2027-01-02T00:07:00+09:00` (crossing local midnight) and XML exported `<StartBoundary>2027-01-01T00:07:00+09:00</StartBoundary>` — the exact same UTC instant (`15:07:00Z`). Restoring `Pacific Standard Time` returned `NextRunTime` to `2027-01-01T07:07:00-08:00`. By contrast, a naive `StartBoundary` registered without an offset (`2026-12-31T07:07:00`) exported without an offset. Combining 2 UTC daily `CalendarTrigger`s, 1 15-minute `TimeTrigger`, and 1 `LogonTrigger` on one task succeeded cleanly. |
| `AtLogOn` trigger with 60-second delay registers without elevation | **confirmed** | Under the non-elevated account with `InteractiveToken` / `LeastPrivilege` (`LogonType Interactive`, `RunLevel Limited`), registering a user-scoped logon trigger (`New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser` with `Delay = 'PT60S'`, or `<LogonTrigger><UserId>...</UserId><Delay>PT60S</Delay></LogonTrigger>` via `-Xml`) succeeded. Registering `-AtLogOn` without `-User` (all users) failed with `Access is denied` as expected without elevation. Task Scheduler normalized `PT60S` to `PT1M` in both CIM and exported XML. |
| Registration date (`RegistrationInfo.Date`) can be set and read back | **confirmed** | Registering via `Register-ScheduledTask -Xml` (or COM `Schedule.Service` with `$td.RegistrationInfo.Date`) persisted `<RegistrationInfo><Date>2026-12-31T20:00:00Z</Date></RegistrationInfo>` verbatim in both `(Get-ScheduledTask).Date` and `Export-ScheduledTask` XML, and the value survived `Disable-ScheduledTask`. Plain `Register-ScheduledTask -Action ...` omits `<Date>` by default, and setting `.Date` on a `New-ScheduledTask` CIM object passed to `Register-ScheduledTask -InputObject` is silently dropped in PowerShell 5.1. |
| Exported XML from a standard account and sanitized T4 fixtures | **confirmed** | `Export-ScheduledTask` succeeded from the non-elevated account and returned `<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">`. Sanitized fixtures were saved with neutral account, SID, and path placeholders. |

### Observed mechanics for downstream implementation (T3 / T4 / T5)

- **Registration mechanism (T3):** Use `Register-ScheduledTask -Xml` (or COM `Schedule.Service`) rather than `New-ScheduledTask` + `-InputObject` so `RegistrationInfo.Date` (UTC ISO-8601 `Z`) is persisted reliably without elevation. Always scope `<LogonTrigger>` with `<UserId>` for the current user.
- **UTC trigger verification (T4 / T5):** Task Scheduler converts `Z` `StartBoundary` values to the host's current `±HH:MM` offset on CIM read and XML export, while leaving floating triggers offset-free. Coverage parsers must require an explicit timezone designator (`Z` or `±HH:MM`) and normalize parsed timestamps to UTC rather than matching a literal `Z` suffix.
- **Duration and default-element parsing (T4 / T5):** Parse `<Delay>`, `<Interval>`, and `<ExecutionTimeLimit>` as ISO-8601 durations (e.g., `PT60S` exports as `PT1M`). Account for schema defaults omitted by `Export-ScheduledTask`: `<RunLevel>` is omitted for `LeastPrivilege`, `<Enabled>` is omitted when `true` (`<Settings><Enabled>false</Enabled>` appears when disabled), `<WakeToRun>` is omitted when `false`, and `<Repetition><Duration>` is omitted when indefinite.
- **XML encoding and identity fields (T4):** `Export-ScheduledTask` emits `<?xml version="1.0" encoding="UTF-16"?>` even when captured as UTF-8 text; parse decoded Unicode text rather than raw UTF-8 bytes. `<Principals><Principal><UserId>` exports as a SID, whereas `<LogonTrigger><UserId>` exports as `DOMAIN\username`.
- **Sanitized T4 fixtures:**
  - [task_v2.xml](../../../tests/fixtures/task_v2.xml) — real `Export-ScheduledTask` output for a v2 multi-trigger task (2 UTC-anchored daily triggers, 15-minute periodic trigger, user-scoped `LogonTrigger` with 60s/`PT1M` delay, `RegistrationInfo.Date`, ownership marker, and `--automation-id`).
  - [task_v1.xml](../../../tests/fixtures/task_v1.xml) — real `Export-ScheduledTask` output for a v1 single periodic-trigger task.
  - [task_disabled.xml](../../../tests/fixtures/task_disabled.xml) — real `Export-ScheduledTask` output for the v2 task after `Disable-ScheduledTask` (`<Settings><Enabled>false</Enabled>`, preserving `<RegistrationInfo><Date>`).
