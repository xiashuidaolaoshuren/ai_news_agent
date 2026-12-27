# AI News Research Agent

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](.python-version)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C?logo=langchain&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](pyproject.toml)
[![Pydantic v2](https://img.shields.io/badge/Pydantic-v2-E92063?logo=pydantic&logoColor=white)](pyproject.toml)
[![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)](src/ai_news_agent/storage.py)
[![Vue 3](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vuedotjs&logoColor=white)](frontend/package.json)
[![TypeScript](https://img.shields.io/badge/TypeScript-6.x-3178C6?logo=typescript&logoColor=white)](frontend/package.json)
[![Vite](https://img.shields.io/badge/Vite-8.x-646CFF?logo=vite&logoColor=white)](frontend/package.json)

A local-first Python research agent that generates **on-demand AI news digests** from **Juya** (default daily bulletin), **Hugging Face** trending models, **GitHub** trending repositories, **Zhihu** practitioner insights, and **Bilibili** sources. It ranks candidates, summarizes them with an LLM (or deterministic offline fakes), persists runs to SQLite, and exposes a **CLI**, a local/remote **HTTP + SSE API**, and a **Vue 3 web UI**.

[Features](#features) · [Screenshots](#screenshots) · [Architecture](#architecture) · [Quick Start](#quick-start) · [Usage](#usage) · [Configuration](#configuration) · [Web UI & API](#web-ui--api) · [Testing](#testing) · [Documentation](#documentation)

---

## Features

- **Multi-source digests:** Juya-only by default, with opt-in support for Hugging Face trending models, GitHub repositories, Zhihu practitioner insights, and Bilibili videos/channels.
- **Deterministic workflow:** LangGraph pipeline (collect → rank → summarize → persist to SQLite) with live progress streaming.
- **Interactive follow-ups:** Instant structured answers from persisted SQLite traces (sources, ranking rationale, confidence caveats) plus a bounded LangGraph tool agent for open-ended questions and source exploration.
- **Historical search:** Search and reopen persisted digest items (`history-search`, `history-show`, and web chat equivalents) without live network calls.
- **Offline-first demo mode:** Run everything locally with `--fake` using deterministic connectors and summarizers—no API keys required.
- **Multiple interfaces:** Console entrypoint (`ai-news-agent`), FastAPI service (`/api/v1` with SSE streaming), and a Vue 3 frontend (`frontend/`).

---

## Screenshots

| Multi-Source Daily Digest | Targeted Model Deep Dive |
|---|---|
| ![Multi-source daily digest view](docs/screenshots/1-digest.png) | ![Targeted deep dive on a Hugging Face model](docs/screenshots/2-deep-dive.png) |

| Dark Mode & History Search | Source & Key Settings |
|---|---|
| ![Dark theme with historical digest search drawer](docs/screenshots/3-history-dark.png) | ![Settings modal for source profiles and API keys](docs/screenshots/4-settings.png) |

---

## Architecture

![AI News Research Agent — System Architecture](docs/architecture/system-architecture.visual-check.1440x900.light.png)

> Explore the interactive diagram (light/dark themes, pan/zoom, guided views, and SVG/PNG export) in [`docs/architecture/system-architecture.html`](docs/architecture/system-architecture.html) (generated from [`docs/architecture/system-architecture.json`](docs/architecture/system-architecture.json)).

---

## Quick Start

### Prerequisites

- **Python 3.11+** (see [`.python-version`](.python-version) for the pinned dev version)
- **[uv](https://docs.astral.sh/uv/)** (recommended) or `pip` + `venv`
- **Node.js / npm** (optional, for running the Vue web frontend)

### Installation

From the repository root:

```bash
uv sync --group dev
```

Without `uv`:

```bash
pip install -e .
pip install "pytest>=8.0"
```

> If `import ai_news_agent` fails outside an editable install, set `PYTHONPATH=src` or install with `-e`.

### Try It Offline (No API Keys)

Run the Milestone 1 smoke tests:

```bash
uv run pytest tests/test_mvp_smoke.py -q
```

Generate a one-shot fake digest (omitted `--sources` defaults to **Juya-only**):

```bash
uv run ai-news-agent digest --fake
uv run ai-news-agent digest --fake --sources huggingface
uv run ai-news-agent digest --fake --sources zhihu
uv run ai-news-agent digest --fake --sources huggingface,zhihu,github
```

Start the local service in fake mode and open the [web frontend](#web-ui--api):

```bash
uv run ai-news-agent service --fake
```

In the chat UI, try:
1. **“Give me today's AI digest”**
2. **“show sources”** (structured follow-up from SQLite)
3. **“Why does the top item matter?”** (demonstrates fake tool-agent fallback behavior)

---

## Usage

Console entrypoint: [`ai-news-agent`](pyproject.toml) → [`cli.main`](src/ai_news_agent/cli.py).

### Live Digests (CLI)

Requires `OPENAI_API_KEY` in `.env` or your shell. Optionally set `GITHUB_TOKEN`, `HUGGINGFACE_TOKEN`, and `ZHIHU_ACCESS_SECRET` for higher rate limits and live Zhihu search.

```bash
# Bare request (Juya-only default)
uv run ai-news-agent digest --timeframe today

# Explicit mixed sources (GitHub + Bilibili, no Juya)
uv run ai-news-agent digest --sources github,bilibili --topics "RAG,agents" --timeframe today

# Hugging Face trending models (opt-in; Hub popularity is not model quality)
uv run ai-news-agent digest --sources huggingface --topics RAG --timeframe today

# Zhihu practitioner insights (opt-in; official search only, no page crawl)
uv run ai-news-agent digest --sources zhihu --topics RAG --timeframe today
```

**Common flags:**

| Flag | Description |
|------|-------------|
| `--sources` | Comma-separated: `juya`, `huggingface`, `github`, `zhihu`, `bilibili` (default: `juya`) |
| `--topics` | Comma-separated topic strings (omit for built-in defaults) |
| `--timeframe` | Passed through to connectors (e.g., `today`) |
| `--top-n`, `--max-items` | Ranking and collection limits |
| `--db-path` | SQLite path for [`DigestStore`](src/ai_news_agent/storage.py) (default: `./digest.sqlite`) |

### Historical Digest Search (CLI)

Search and reopen **persisted** digest items from SQLite (no live connector calls, no Hub enrich-on-open):

```bash
uv run ai-news-agent history-search \
  --query "RAG agents" \
  --sources huggingface,zhihu \
  --since 2026-08-01 \
  --db-path ./digest.sqlite

uv run ai-news-agent history-show d12:r3 --db-path ./digest.sqlite
```

- `history-search` flags: `--query`, `--sources`, `--topics`, `--since`, `--until` (`YYYY-MM-DD`, UTC), `--limit` (default `10`), `--db-path`. Exits **0** on success (including zero matches), **2** on validation errors (bad source, date range, or token), and **1** on runtime failures.
- `history-show` prints one saved item by `d<digest_id>:r<rank>` token. Exits **0** when found, **2** when not found or invalid.
- The web chat supports the same prompts (`search history …`, `open history dN:rN`).

### Chat & Follow-Up Behavior

The browser UI and HTTP API delegate to [`ChatService`](src/ai_news_agent/services/chat.py):

1. **Historical digest search** (`search history …`, `open history dN:rN`) — SQLite-only lookup; intercepts before the digest workflow and before latest-digest follow-up routing. Works in `--fake` mode and is **persist-only** (does not alter latest-digest follow-up context).
2. **Digest requests** (keywords like “digest”, URLs, source toggles) — runs the deterministic LangGraph workflow (collect, rank, summarize, persist) with streaming progress, then streams the final digest text.
3. **Follow-ups** (against the latest saved digest in SQLite), routed in order:
   1. **Structured prompts** → instant answers from persisted traces (`show sources`, `Which item should I study first?`, `Any confidence caveats?`).
   2. **Open-ended / source-exploration** → bounded LangGraph tool agent (`run_session_followup` in [`interface_router.py`](src/ai_news_agent/tools/interface_router.py)) over registry tools in [`tools/registry.py`](src/ai_news_agent/tools/registry.py) (`load_latest_digest`, `get_digest_item`, `get_source_trace`, `get_ranking_explanation`, `search_juya_ai_news`, `search_github_ai_news`, `search_bilibili_ai_news`, `search_huggingface_trending_models`, `search_zhihu_practitioner_insights`).
   3. **Legacy fallback** → `chat_model.generate_followup_reply` when no tool agent is configured.
   4. **Guidance** → static hint when neither tool agent nor chat model is available.

**Example prompts:**

| Category | Example |
|----------|---------|
| Digest | `Give me today's AI digest` |
| History search | `search history for RAG agents from huggingface,zhihu since 2026-08-01` |
| History open | `open history d12:r3` |
| Structured | `show sources`, `Which item should I study first?`, `Any confidence caveats?` |
| Open-ended | `Why does the top item matter for RAG agents?` |
| Source exploration | `Search Juya for agent news`, `Search Hugging Face for trending RAG models`, `Search GitHub for langgraph agents`, `Search Zhihu for practitioner insights on RAG`, `Search Bilibili for RAG tutorials` |

> In **fake mode** (`service --fake`), open-ended and source-exploration prompts return a fixed offline guidance message rather than live search results.

**Stored research commands:** After a research turn, its reply names `Research record "<request-id>"`. Send `Research record "<request-id>": <question>` to ask about saved evidence without a new fetch, `Continue` (with the continuation request field) to investigate the remaining gap from saved evidence, or `Refresh: <question>` to authorize new bounded retrieval.

### Source Toggles & Targeted Digests

The web composer provides **session-sticky** checkboxes for `juya`, `huggingface`, `github`, `zhihu`, and `bilibili` (**Juya selected by default**), plus **Items per source** (default `5`, range `1–20`). CLI and web API share the canonical source registry in [`sources.py`](src/ai_news_agent/sources.py) (`DEFAULT_SOURCE_NAMES` resolves bare requests to Juya-only). Section order in mixed digests is primary intent first, then Juya → Hugging Face → GitHub → Zhihu → Bilibili.

You can override toggles per message with natural language (`Give me today's AI digest from github only`, `use juya and huggingface for today's digest`) or include explicit URLs/channels parsed via [`intent.py`](src/ai_news_agent/intent.py):

- `Digest https://daily.juya.uk/` (use `--output-style editorial --output-language zh-CN` for a compact Chinese issue index)
- `Digest https://github.com/langchain-ai/langgraph`
- `Digest https://www.bilibili.com/video/BV1xxxxx`
- `Digest bilibili channel 285286947`
- `Digest github user openai and https://www.bilibili.com/video/BV1demo0001`

> **Juya targeting is website-only.** The legacy GitHub repo `jujuyaya/juya-ai-daily` is rejected with an actionable error pointing to `https://daily.juya.uk/` (see [`intent.py`](src/ai_news_agent/intent.py)).

### Scheduled Digest Delivery (Windows)

On Windows, the app never installs a background task automatically. Instead, you generate and inspect a PowerShell script and run it yourself to register a user-level Task Scheduler entry that runs `ai-news-agent scheduled-run --db-path <abs-path>` every 15 minutes.

**Setup:**

1. Open the local **Settings → Schedule** page (loopback only; remote clients cannot change schedule settings or fetch the setup script), configure your schedule and delivery channels, and download/copy the generated PowerShell setup script.
2. Inspect the script before running it. It contains **no secrets** (it never embeds API keys, tokens, or passwords and does not read environment variables).
3. Run the script in PowerShell:
   ```powershell
   powershell.exe -ExecutionPolicy Bypass -File .\setup-ai-news-agent-schedule.ps1
   ```
4. The registered task (`AI News Agent Scheduled Digest` in `\`) runs for the current user while signed in or locked (`Interactive`), without elevation (`Limited`) and without wake timers (`WakeToRun = False`). It recovers missed starts (`StartWhenAvailable`), skips overlapping runs (`IgnoreNew`), and stops after 30 minutes.
5. **Working directory matters:** `.env` auto-loading and the default rotating log path (`logs/ai-news-agent.log`) both resolve relative to the current working directory. Always keep the task's working directory set to the same directory your service uses.
6. **Re-running the script is safe:**
   - If the existing task matches the desired settings, the script prints that it is up to date and exits without making changes.
   - If the existing task carries the `[ai-news-agent:scheduled-digest:v1]` marker in its description and differs, the script prints every differing field (`current` vs. `desired`) and asks for confirmation before updating.
   - If an unrelated task already exists with the same name (missing the ownership marker), the script refuses to modify it and exits `1`.
7. To check what the scheduled runner would do without running generation or delivery:
   ```powershell
   uv run ai-news-agent scheduled-run --db-path C:\path\to\digest.sqlite --dry-run
   ```

**Removal:**

Run in PowerShell:

```powershell
Unregister-ScheduledTask -TaskName 'AI News Agent Scheduled Digest'
```

Or open `taskschd.msc`, find `AI News Agent Scheduled Digest` in the root Task Scheduler Library folder (`\`), and delete it.

**Where failures appear:**

- **Settings → Schedule tab:** Keeps the last check time/status separate from the last delivery outcome. Successful hand-offs are reported as **accepted by provider** (never "delivered").
- **Application log:** `logs/ai-news-agent.log` (relative to the task working directory, or overridden by `AI_NEWS_AGENT_LOG_PATH`).
- **Windows Task Scheduler (`taskschd.msc`):** Check the task's **Last Run Result** column and **History** tab.
- **CLI exit codes (`scheduled-run`):** `0` when not due, skipped because another check is running, quiet, generated, or dry run succeeded; `1` on runtime, lock, generation, or delivery failures (including `failed`, `unknown`, or deadline-skipped); `2` on invalid schedule configuration or CLI arguments.

<details>
<summary>Troubleshooting Bilibili HTTP 412</summary>

1. Confirm startup log shows `bilibili env: ... credential_available=True`.
2. If cookies are missing, set `BILIBILI_SESSDATA`, `BILIBILI_BILI_JCT`, and `BILIBILI_BUVID3` in `.env` (from browser cookies).
3. If cookies are loaded but you still see `anti_bot_blocked`, tune network settings:
   - `BILIBILI_HTTP_CLIENT=curl_cffi` (when installed)
   - `BILIBILI_IMPERSONATE=chrome131`
   - `BILIBILI_PROXY_URL=http://127.0.0.1:7890` (or your proxy)
4. Prefer specific video URLs when channel feeds are blocked.
5. After a run, ask **show caveats** to distinguish `auth_required_*` (login) vs `anti_bot_blocked` (WAF/fingerprint).
6. Some videos have no CC/AI subtitles at all; follow-up enrichment will show `subtitle_unavailable` (not a network or login failure).

</details>

---

## Configuration

Copy [`.env.example`](.env.example) to `.env` and fill in values as needed (never commit secrets).

**Auto-loading:** Local `ai-news-agent` entrypoints search `./.env` in the current working directory, then the first `.env` found in parent directories. Existing shell environment variables are **never** overwritten.

**Storage & Credential Encryption:** SQLite defaults to `./digest.sqlite` (override with `--db-path`). Credentials saved in Settings are encrypted inside SQLite. A local live service without `AI_NEWS_AGENT_SECRET_KEY` creates a private sidecar key at `<database>.key` on first start and reuses it afterward. Both `*.sqlite` / `*.db` and `*.key` are gitignored—**back them up and restore them together**, or saved credentials become unreadable. Remote mode and fake mode never read or create the sidecar.

### Environment Variables

| Variable | When needed | Purpose |
|----------|-------------|---------|
| `OPENAI_API_KEY` | Live digest + live browser tool follow-ups | Digest summarization (`build_chat_model`) and tool-calling follow-ups (`build_tool_chat_model`) via [`llm.py`](src/ai_news_agent/llm.py) |
| `OPENAI_BASE_URL` | Optional | Custom gateway / compatible endpoint (applies to both summarization and tool agent) |
| `OPENAI_MODEL` | Optional | Model name (default `gpt-4o-mini`) |
| `GITHUB_TOKEN` | Optional | Higher GitHub API rate limits ([`connectors/github.py`](src/ai_news_agent/connectors/github.py)) |
| `HUGGINGFACE_TOKEN` | Optional | Higher Hugging Face Hub rate limits ([`connectors/huggingface.py`](src/ai_news_agent/connectors/huggingface.py)) |
| `ZHIHU_ACCESS_SECRET` | Live Zhihu practitioner search | Zhihu Developer Platform Access Secret, sent as Bearer ([`env.py`](src/ai_news_agent/env.py)) |
| `BILIBILI_SESSDATA` | Optional | Bilibili session token ([`env.py`](src/ai_news_agent/env.py)) |
| `BILIBILI_BILI_JCT` | Optional | Bilibili CSRF token (often required with `SESSDATA`) |
| `BILIBILI_BUVID3` | Optional | Bilibili device id cookie (helps avoid HTTP 412) |
| `BILIBILI_HTTP_CLIENT` | Optional | `curl_cffi`, `httpx`, or `aiohttp` (if installed in `bilibili-api`) |
| `BILIBILI_PROXY_URL` | Optional | HTTP proxy for `bilibili-api` requests |
| `BILIBILI_IMPERSONATE` | Optional | Browser TLS fingerprint for `curl_cffi` (e.g., `chrome131`) |
| `BILIBILI_TIMEOUT_SECONDS` | Optional | Request timeout override for `bilibili-api` |
| `AI_NEWS_AGENT_SECRET_KEY` | Saved credentials | Optional Fernet key override (replaces `<database>.key` sidecar) |
| `AI_NEWS_AGENT_ACCESS_TOKEN` | Remote mode | Owner bearer token required on every `/api/v1` route except `/health` |
| `AI_NEWS_AGENT_REMOTE` | Optional | `1`/`true`/`yes`/`on` enables remote mode without `--remote` |
| `AI_NEWS_AGENT_CORS_ORIGINS` | Deployed frontend | Comma-separated browser origins for CORS (wildcards rejected; unset keeps loopback dev origins) |
| `AI_NEWS_AGENT_ALLOW_LOCAL_LLM` | Optional | `1`/`true`/`yes`/`on` lets remote mode use a local/private/plain-HTTP LLM base URL |
| `AI_NEWS_AGENT_RESEARCH_SCOPES_FILE` | Optional | Path to a JSON list of application-verified `ApprovedResearchScope` grants for entry-bound research (exact source/subject match, entry point linked from saved original page). Requires a `tiktoken`-known model or `deepseek-flash` (DeepSeek official tokenizer, pinned revision/checksum, downloaded on first use; thinking off, JSON mode). |
| `AI_NEWS_AGENT_LOG_LEVEL` | Optional | `DEBUG`, `INFO` (default), `WARNING`, `ERROR` |
| `AI_NEWS_AGENT_LOG_PATH` | Optional | Rotating log file path (default: `logs/ai-news-agent.log`) |
| `AI_NEWS_AGENT_LOG_MAX_BYTES` | Optional | Rotate when log exceeds size in bytes (default: `2000000`) |
| `AI_NEWS_AGENT_LOG_BACKUP_COUNT` | Optional | Number of rotated log backups kept (default: `3`) |

---

## Web UI & API

### Running the Backend Service

`ai-news-agent service` starts a FastAPI app serving `/api/v1` (OpenAPI docs at `http://127.0.0.1:8765/docs`):

```bash
# Offline (no network, no API key)
uv run ai-news-agent service --fake --host 127.0.0.1 --port 8765 --db-path ./digest.sqlite

# Live (requires OPENAI_API_KEY)
uv run ai-news-agent service --port 8765 --db-path ./digest.sqlite
```

Flags: `--host` (default `127.0.0.1`), `--port` (default `8765`), `--db-path` (default `./digest.sqlite`), `--fake`, `--remote`.

Quick health check:

```bash
curl -s http://127.0.0.1:8765/api/v1/health
curl -s -X POST http://127.0.0.1:8765/api/v1/sessions
```

### Running the Vue Frontend (`frontend/`)

Vite serves the UI on `http://127.0.0.1:5173` (allowlisted by default CORS):

```bash
npm --prefix frontend install
npm --prefix frontend run dev
```

- Copy `frontend/.env.example` to `frontend/.env.local` to override `VITE_API_BASE_URL` (default `http://127.0.0.1:8765`).
- Regenerate the typed client (`frontend/src/api/generated/` via `@hey-api/openapi-ts`) after backend OpenAPI changes:
  ```bash
  npm --prefix frontend run gen:api:spec
  npm --prefix frontend run gen:api
  ```
- Frontend scripts: `dev`, `build`, `typecheck`, `test`, `gen:api`, `gen:api:spec`.

### Local vs. Remote Deployment

- **Local mode (default)** is **loopback-only** (`127.0.0.1`, `::1`). Reads are open on loopback and credential writes accept loopback clients only. **Do not** expose local mode beyond loopback or behind a reverse proxy.
- **Remote mode** (`--remote` or `AI_NEWS_AGENT_REMOTE=1`) requires `AI_NEWS_AGENT_ACCESS_TOKEN`. Every `/api/v1` route except `/health` checks `Authorization: Bearer <token>` in constant time (missing/invalid returns `401`). The browser keeps the token in `sessionStorage`.
  ```bash
  AI_NEWS_AGENT_ACCESS_TOKEN=… AI_NEWS_AGENT_CORS_ORIGINS=https://app.example \
    uv run ai-news-agent service --remote --host 0.0.0.0 --port 8765
  ```
- In remote mode, LLM base URLs saved in Settings must be HTTPS on a public address (unless `AI_NEWS_AGENT_ALLOW_LOCAL_LLM=1`).
- Remote deployments **require HTTPS termination and reverse-proxy enforcement** for bounded request body sizes (e.g. `client_max_body_size`), concurrent-spend limits, and `401` rate-limiting.

<details>
<summary>HTTP Routes, SSE Protocol, and DigestView Metadata</summary>

| Method and path | Purpose |
|---|---|
| `GET /api/v1/health` | `{"status": "ok", "fake": bool}` |
| `GET /api/v1/sources` | Canonical sources, defaults, and opt-in metadata |
| `POST /api/v1/sessions` | Create a session |
| `GET /api/v1/sessions` | List sessions, newest activity first, opaque cursor |
| `GET /api/v1/sessions/{id}` | Session metadata |
| `PATCH /api/v1/sessions/{id}` | Rename or update source preferences |
| `DELETE /api/v1/sessions/{id}` | Delete an inactive session (`409` while a request is active) |
| `GET /api/v1/sessions/{id}/messages` | Transcript page; digest-linked assistant messages include `DigestView` |
| `POST /api/v1/sessions/{id}/messages` | Send a message; response is `text/event-stream` |
| `GET /api/v1/sessions/{id}/requests/{request_id}` | Durable request status (reconnect without resuming the byte stream) |
| `POST /api/v1/sessions/{id}/requests/{request_id}/cancel` | `202` only before digest persistence; `204` afterward |
| `GET /api/v1/sessions/search?q=` | Lexical session search, one hit per session, opaque cursor |
| `GET /api/v1/history/search` | Historical digest search |
| `GET /api/v1/history/{dN:rN}` | Persist-only historical item (`markdown`, optional `entry`, plus `dN:rN` token) |

**Chat SSE (`POST /api/v1/sessions/{id}/messages`):** Uses `fetch` + `ReadableStream` (`event: <name>` + JSON `data:`). Events in order: `started`, `progress`, `delta`, `digest` (digest results only), then terminal `done` or `error`. Dropped clients do not stop persistence; reconnect by polling request status and reloading the transcript. Reusing a finished `client_request_id` replays the stored outcome.

**Juya story mode (web only):** `POST .../messages` accepts optional `"juya_item_mode": "stories"` (default `"issue"`) for that message only.

**`DigestView` presentation metadata** (additive, nullable on old digests):
- **GitHub / Hugging Face:** `owner` (`name`, `profile_url`, `avatar_url`, `type`: `organisation` or `person`).
- **GitHub:** `preview_image_url`, `stars`, `language`, `stars_today` (`int` or `null`).
- **Hugging Face:** `base_model` (`string` or `null`, from family representative).
- **Juya:** `item_type` (`issue` or `story`), optional `issue` (`id`, `date`, `url`, `cover_url`, `lead_title`), and optional `story` (`number`, `section`, `original_url`).

**Milestone 8B additive fields:**

| Field | Where | Nullability |
|---|---|---|
| `digest_id` | `MessageOut`; SSE `digest` event (`DigestPayload`) | `null` on user and non-digest assistant messages; required integer on live `digest` event. |
| `warnings` | `MessageOut`; SSE `digest` event | Always a list (`[]` when none). |
| `digest_count` | `SessionOut` | Non-null integer counting succeeded requests with a `run_id`. |
| `active_request_id` | `SessionOut` | `string` or `null` (set only while a request is `active`). |
| `source`, `status`, `count` | SSE `progress` event (`ProgressPayload`) | `null` for non-connector lines. `status`: `running`/`done`/`failed`. `count`: integer on `done`. `stage` always sent. |
| `topics` | `HistorySearchMatchOut` | Always a list in saved digest order (`[]` when none). |

</details>

---

## Testing

```bash
# Full test suite
uv run pytest

# Milestone 1 smoke tests only (offline)
uv run pytest tests/test_mvp_smoke.py -q

# Optional live Bilibili smoke test (requires network; set BILIBILI_* in .env if HTTP 412 occurs)
RUN_LIVE_BILIBILI=1 uv run pytest -m live tests/test_connectors_bilibili_live.py -q
```

---

## Known Limitations

- **Connectors:**
  - **Juya:** Default bare digest source (`daily.juya.uk` RSS + per-issue markdown enrichment). Website URL only; legacy GitHub repo alias is rejected.
  - **Hugging Face:** Opt-in trending models only (not datasets or Spaces); Hub `trending_score` + downloads/likes is not a quality metric.
  - **GitHub:** Opt-in; ranks repos by momentum (`star count × recency`), not historical star velocity.
  - **Zhihu:** Opt-in official search API only (deterministic `实战/踩坑`, `部署/成本`, `评测/对比` lenses; max 3 calls). Linked pages are never crawled; thin results are discovery-only.
  - **Bilibili:** Metadata-first at digest time; follow-up enrichment adds subtitles when available (`subtitle_unavailable` otherwise; see [`connectors/bilibili.py`](src/ai_news_agent/connectors/bilibili.py)).
- **Tool layer:** Bounded iteration cap; fake mode does not run a real tool-calling model or live connector search.
- **Web API:** Single-owner local/remote model (no multi-user accounts or visitor isolation); session search is lexical (embeddings/memory RAG are out of scope).
- **Out of scope:** Linux/macOS scheduling, cloud deployment automation, arXiv / generic RSS connectors, vector RAG.

---

## Documentation

### Milestone Status

- **Milestone 1 (Local Digest MVP):** Complete (LangGraph workflow, SQLite storage, connectors, ranking, summarization, chat follow-ups, CLI smoke mode, tests).
- **Milestone 2 (LLM tool usage layer):** Complete (bounded tool-calling for follow-up inspection and connector search).
- **Milestone 3 (OpenClaw integration & Gradio UI):** Removed in October 2026 in favor of the Vue web UI and CLI ([ADR-0011](docs/adr/0011-remove-gradio-ui-and-openclaw-integration.md)).
- **Milestone 6 (AI ecosystem & practitioner signals):** Complete (opt-in Hugging Face & Zhihu connectors, kind-aware ranking, canonical source registry).

### Agreed Future Design

The [agent-loop and entry-bound research design](docs/superpowers/specs/2026-10-29-agent-loop-and-entry-research-design.md) is **agreed but not implemented**. It preserves predictable digest workflows while adding explicitly authorized, bounded research about a selected saved entry. Ordinary **Ask about this** remains evidence-only. See [ADR-0016](docs/adr/0016-hybrid-agent-loop-and-separate-research-records.md) for architectural trade-offs.

### Specs, Plans, and ADRs

- [Design spec (Milestone 1)](docs/superpowers/specs/2026-05-02-ai-news-research-agent-design.md) · [Implementation plan (T1–T14)](docs/superpowers/plans/2026-05-02-ai-news-research-agent-plan.md)
- [Milestone 2 LLM tool usage layer plan](docs/superpowers/plans/2026-05-21-llm-tool-usage-layer-plan.md)
- [Milestone 6 AI ecosystem & practitioner signals design](docs/superpowers/specs/2026-08-16-ai-ecosystem-and-practitioner-signals-design.md) · [Plan](docs/superpowers/plans/2026-08-16-ai-ecosystem-and-practitioner-signals-plan.md) · [ADR-0002](docs/adr/0002-milestone-6-ecosystem-and-practitioner-signals.md)
- [Milestone 8A.1 web API & sessions design](docs/superpowers/specs/2026-09-11-milestone-8a1-web-api-and-sessions-design.md) · [Plan](docs/superpowers/plans/2026-09-11-milestone-8a1-web-api-and-sessions-plan.md)
- [Historical OpenClaw integration design](docs/superpowers/specs/2026-06-08-openclaw-integration-design.md) · [ADR-0011 (removal)](docs/adr/0011-remove-gradio-ui-and-openclaw-integration.md)
