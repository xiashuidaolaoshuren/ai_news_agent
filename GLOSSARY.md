# AI News Research Agent

Local-first on-demand digest of AI learning signals from distinct source kinds. Language here is product/domain vocabulary only.

## Language

### Sources

**Juya**:
A curated daily AI bulletin published on the Juya website, and the default source when a digest request names none. It is a source of its own, separate from **GitHub (ecosystem signal)**.
_Avoid_: GitHub special case, generic RSS

**Bilibili**:
An opt-in source of video learning signals. It is also a **Hidden source**.

**GitHub (ecosystem signal)**:
An opt-in source of open-source momentum signals, where each item is a **Trending repo**.
_Avoid_: News feed, generic RSS

**Hugging Face (model momentum signal)**:
A source of currently notable models, judged by the Hub's own momentum evidence. Each item is a **Trending model**.
_Avoid_: News feed

**Hugging Face comparison table**:
The table that presents **Hugging Face (model momentum signal)** results for both search and digest, with one row per **Model family**.

**Digest presentation chrome**:
The optional emoji decoration on a digest's titles, labels, and column headers. It is presentation only and carries no meaning of its own.

**Zhihu (practitioner insight signal)**:
A source of Chinese-language practitioner lessons, trade-offs, and pitfalls on AI topics, where each item is a **Practitioner insight**.
_Avoid_: arXiv substitute, generic web search

**OpenRouter (callable-model signal)**:
A source of models that can be called through one API, where each item is a **Callable model**. It is distinct from **Hugging Face (model momentum signal)**, and the same model may appear in both.
_Avoid_: Usage ranking, quality ranking

**Callable model**:
One OpenRouter model listing, with its provider, context length, token prices, and input types.

**Free token pricing**:
A **Callable model** whose input and output token prices are both explicitly zero. A missing or invalid price is unknown, not zero.
_Avoid_: Free model

**Hidden source**:
A source left out of discovery and source suggestions, which still works when asked for by name and keeps its past results.
_Avoid_: Disabled source, removed source

**Related coverage**:
The link between digest entries that confidently name the same model or product, including its version, size, and variant. The entries stay separate.
_Avoid_: Duplicate, topical similarity

**Practitioner insight**:
The single Zhihu item: one traceable search result, valued for its practical experience, trade-off, or pitfall.
_Avoid_: Synthesis, summary of related results

**Trending repo**:
The single GitHub item: a repository showing notable momentum under a topic.
_Avoid_: Release, README snippet

**Stars today**:
The star gain GitHub itself reports for a **Trending repo** on its daily trending list. A repository outside that list has none.
_Avoid_: Star delta since the last digest

**Trending model**:
The single Hugging Face item: a **Model family** with notable current Hub momentum, shown through its **Family representative**.
_Avoid_: Best model, benchmark winner

**Model family**:
Hub model repositories that share architecture version, parameter size, and product variant, whoever publishes them and however they are packaged. A different size or product variant is a different family.

**Family representative**:
The repository shown for a **Model family**: the member with the highest trending score.

**Display rank**:
The 1-based position shown before a digest entry or search row. Within a digest it runs continuously across source sections.
_Avoid_: Section rank, Hub list index

**Release**:
Information on what a **Trending repo** shipped, added to its entry as later enrichment.

### Follow-up

**Follow-up action**:
The suggested next learning move on a digest entry: read, watch, try, or build. It is not a follow-up message from the user.
_Avoid_: Follow-up, follow-up section

**Structured follow-up**:
A predictable inspection of a saved digest through a fixed set of phrases: show sources, study first, caveats, and rank.
_Avoid_: Open-ended chat

**Targeted follow-up**:
A follow-up bound to one saved entry in the current conversation, identified by its digest and **Display rank**. It leaves the conversation's latest digest unchanged.

**Deep dive**:
The **Targeted follow-up** that returns the **Rank deep-dive** of the selected entry.

**Ask about this**:
The **Targeted follow-up** that answers a typed question from the selected entry's evidence alone, saying when that evidence is insufficient.

**Rank deep-dive**:
The structured reply about the entry at one **Display rank**, shaped by its source. **Juya**, **Hugging Face (model momentum signal)**, and **Zhihu (practitioner insight signal)** each have their own form.
_Avoid_: Follow-up section

**Issue deep-dive**:
The Juya **Rank deep-dive**: one **Juya daily issue** expanded into its sub-news.

**Juya daily issue**:
The default Juya item: one whole daily bulletin.

**Juya bulletin story**:
One numbered story from a **Juya daily issue**, used as a digest item of its own when story mode is requested.

**Digest presentation metadata**:
The approved descriptive details about a digest entry, such as its publisher and cover image, drawn from saved evidence and shown alongside it.
_Avoid_: Raw evidence

**Hugging Face family card**:
The Hugging Face **Rank deep-dive**: the **Model family** at that **Display rank**, with its representative, statistics, publisher, and model description. It states that popularity is not quality.

**Zhihu practitioner-insight card**:
The Zhihu **Rank deep-dive**: the one **Practitioner insight** at that **Display rank**, led by its evidence and marked with the evidence's limits.

**Historical digest search**:
Finding past saved digest entries by text, source, topic, or date.
_Avoid_: Vector memory, conversation memory, trend synthesis

**Historical item reference**:
A stable pointer to one saved digest entry, made of the digest's identity and the entry's original **Display rank** (written `dN:rN`).

**History show**:
A read-only **Rank deep-dive** of one past entry, opened by its **Historical item reference**. It does not change what later follow-ups refer to.

**Session**:
A durable browser conversation with its own messages, source selection, and latest digest. It handles one **Session Request** at a time.
_Avoid_: Cookie, login session, browser tab, user account

**Shared-interface context**:
The latest saved manual digest that belongs to no **Session**, and that CLI **Structured follow-ups** inspect.
_Avoid_: Global latest digest

**Session Request**:
One user-initiated chat execution within a **Session**, from accepted message to one outcome: succeeded, failed, cancelled, or interrupted. Its identity is tied to exactly what was submitted.
_Avoid_: User message, digest run

### Research

**Evidence-only follow-up**:
An explanation or inspection limited to its permitted saved evidence, stating what is missing.

**Research request**:
An explicitly authorized investigation of a question about one selected saved entry, gathering further evidence within that entry's permitted sources.
_Avoid_: Ask about this, new digest, discovery, comparison

**Research record**:
The saved result of one **Research request**: the question, evidence used, attribution, answer, and limitations. It is separate from the original digest.

**Research follow-up**:
A question about a **Research record**, answered from its saved evidence without retrieving anything new.
_Avoid_: Refresh

**Research continuation**:
A new authorized **Research request** that picks up the unresolved question of an earlier **Research record**, leaving that record unchanged.
_Avoid_: Retry, replay

**Original source (research)**:
The page or repository behind the selected entry, where its research is allowed to start. It may be third-party coverage and is not authoritative for every claim it makes.
_Avoid_: Official source

**Verified maintainer documentation**:
Documentation whose publisher is established as responsible for the exact project, model, or variant researched, whether the original developer or a community maintainer.
_Avoid_: Official documentation

**Verified documentation scope**:
The approved project-specific area of **Verified maintainer documentation** that a **Research request** may navigate.
_Avoid_: Whole domain, unrestricted web research

### Browser conversation

**Digest request (conversation)**:
A browser message asking for fresh signals, in English or Chinese, whether or not it uses the word "digest". It produces one digest run.

**Digest follow-up**:
A browser message about a digest already in the conversation, answered from its saved evidence. Asking for different freshness, sources, or timeframe makes it a **Digest request (conversation)** instead.

**General explanation**:
An answer from general knowledge to a standalone question that neither asks for fresh signals nor refers to a saved entry. It is labelled as general knowledge.
_Avoid_: Digest result

**Unresolved clarification**:
The single pending question asked when a browser request is genuinely ambiguous. A short reply completes the original request, while a self-contained new request replaces it.

**Resolved request**:
The options a **Digest request (conversation)** actually ran with: sources, counts, time windows, language, audience, and topic.
_Avoid_: Composer selection

**No eligible results**:
A completed collection that found nothing matching the request's sources, filters, and timeframe.
_Avoid_: Failed collection, empty digest

**Collection failure**:
A selected source that did not complete collection. It is not evidence that no matching items exist.
_Avoid_: No results

**Partial results**:
A digest in which at least one selected source returned eligible entries and at least one had a **Collection failure**.

**Run again**:
A new collection with fresh data that repeats an earlier **Resolved request**.
_Avoid_: Replay

### Scheduled delivery

**Digest schedule**:
The owner's single standing instruction for a daily digest: when it runs, what it covers, and which **Delivery channels** receive it.
_Avoid_: Session, scheduled task

**Scheduled check**:
One periodic look, prompted by the operating system, at whether a **Scheduled run** or retry is due.
_Avoid_: Daily digest, delivery attempt

**Scheduled run**:
The digest owed for one local calendar date, from generation through delivery. Retries belong to the same run.
_Avoid_: Scheduled check, Run again

**Scheduled digest**:
The saved digest produced by a **Scheduled run**. It belongs to no **Session** until the owner starts a chat from it, and never becomes **Shared-interface context**.
_Avoid_: Session digest

**Delivery channel**:
An outbound route to one confirmed destination for a digest message: email, WeCom group bot, or WhatsApp.
_Avoid_: Personal WeChat

**Delivery attempt**:
One submission of a message to a **Delivery channel**'s provider. The provider accepting it is not proof that the recipient got it.

**Delivery record**:
The saved status and history of one channel's delivery for a **Scheduled run**, or of one test send.

### Shared

**NewsItem**:
A candidate collected from any source, in one common shape, before ranking and summarization.
_Avoid_: Article

**SourceKind**:
The source family a **NewsItem** came from.

**Item count**:
The most entries one source may contribute to a result. A shortfall is shown rather than filled by relaxing filters.
_Avoid_: Exact count, guaranteed count

**Juya all**:
The Juya **Item count** choice meaning every eligible **Juya bulletin story** in the issues the request selects.
_Avoid_: Unlimited, full archive

**Output language**:
The language of generated digest text and entry labels: source default, English, or Simplified Chinese. Original titles, quotations, names, and identifiers stay as collected.

**Source profile**:
The saved settings for one source, shared across every conversation and interface that uses the same digest archive.
_Avoid_: Session preference, web preference

**Owner access token**:
The shared credential that identifies the single owner of a remotely reachable app.
_Avoid_: User account, login, provider API key

**Provider credential**:
A credential the app uses to call a source, a language-model service, or a delivery service.
_Avoid_: Owner access token

**Unreadable credential override**:
A saved **Provider credential** that exists but cannot be read, which blocks whatever depends on it.
_Avoid_: Unset credential

**Source selection**:
Which sources run for a digest: **Juya** alone when the request gives no platform cue, otherwise those it names or clearly implies.

**Cross-source ranking**:
The ordering of a digest that mixes sources: each source is ranked by its own measures and shown in its own section, not interleaved into one list.
