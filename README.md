# Nycti

Nycti is a Discord bot for a private friend server. It answers mentions and replies by default, with optional
explicit-name and allowlisted ambient invocation. It can look things up, run small calculations, fetch market data,
summarize links/videos, set reminders, and keep a small amount of opt-in memory.

Under the hood, Nycti is built as a bounded agent loop: it decides when to run the model, what context and tools
to expose, how tool results return to the model, and when to stop or recover from provider failures.

Requests use one standard grounded execution budget. Explicit `/depth` overrides can select quick or deep budgets;
wording heuristics do not silently change the model or deadline. Every configured safe read tool remains callable.
The model can invoke bounded web-only `deep_research` for complex research, or call specialized tools directly and
concurrently for independent inputs.

## What It Does

Nycti is meant to be useful in normal Discord conversations without processing every message. It supports:

- current web, image, URL, and YouTube transcript lookup
- UTF-8 text attachments (Markdown, text, CSV, JSON, and common code files) from the current message
  or reply chain: up to 3 files, 256 KiB per file, 6,000 characters per file and 12,000 total;
  oversized/unreadable files and truncation are labeled. PDF, Office, audio and video are not decoded.
- stock quotes with typed personal/shared watchlists, complete basket updates, public-company valuation inputs,
  recent/long-range history, extended-hours data, and annual distribution/price comparisons
  (current updates use the latest session; explicit session requests remain strict, and fully failed reports
  return to the agent for recovery rather than ending the reply)
- bounded older Discord context retrieval when the recent window is not enough
- on-demand StockScan reported ATH/history and StockAnalysis regular/pre/post-market page lookups through
  `url_extract` (`market_source=stockscan` or `stockanalysis`, plus a simple U.S. stock `symbol`, instead of `url`);
  exact public URLs also work for other listings. Normal lookups read bounded public HTML directly,
  respect robots policies (cached for 24 hours and warmed concurrently at startup), and cache parsed
  results for 15 seconds. Different pages can fetch concurrently, with at most two page reads at once.
  Unexpected layouts fall back to
  Tavily extraction when configured. Custom extraction queries use Tavily; no browser/JavaScript is needed
  for the direct path. Page-reported ATHs are not verified full-history maxima.
- `price_hist` accepts one symbol or a batch of up to 20. Twelve Data credit exhaustion opens a shared
  60-second cooldown across quote/history requests; history automatically tries Yahoo with bounded concurrency
  and a five-minute cache for bounded recent candles, then StockScan reported peaks when appropriate. Full
  candle histories are reduced and discarded rather than retained in the cache. Partial failures retain
  successful symbols. Coverage and adjustment basis remain explicit; partial extrema are not verified ATHs.
- Watchlist price reports appear as deterministic shaded PNGs in Discord. Red/green intensity caps at
  -15%/+15%; displayed returns are never capped. Regular and extended sessions appear side by side,
  with independent return shading and explicit comparison bases, without a footer.
  Ask for a text list to skip the image; text is also retained if rendering or attachment permission is unavailable.
  Moves below -25% or above +25% in either session get a comically oversized, tilted photographic
  mushroom-cloud or Gigachad sticker at 40% opacity with a random 8-22 degree tilt,
  keeping underlying values visible.
  These are page observations, not a guaranteed live feed or a full-history candle API. Retain adjustment,
  coverage, timestamp, session and delay qualifications; Yahoo remains the overnight quote source.
- restricted Python calculations and graph analysis with allowlisted `math`, `statistics`, `numpy`, and `networkx`
- reminders and explicitly requested cross-channel messages
- retained Discord member names for resolving natural in-channel address/ping requests
- selective long-term memory and compact user profiles
- reinforced procedural memory for recurring multi-tool workflows
- operational debug logs, timing summaries, and built-in benchmarks

## Agent Control Loop

1. **Trigger gate:** Ignore ordinary server traffic by default. Mention/reply invocation is the compatible default;
   deployments can also enable a leading explicit name or conservative ambient questions in allowlisted channels.
   Ambient invocation applies deterministic scope/rate gates, then a tiny economy-model addressedness classifier;
   it rejects messages aimed at other users, fails closed, and has a per-user/channel cooldown.

2. **Context assembly:** Build a small prompt from recent context, reply chains, linked messages, relevant images,
   matching retained member identities, and relevance-gated memory or date blocks. Active market watchlists are
   loaded as compact typed state instead of competing with prose during snapshot compaction. A complete Discord
   cache avoids REST; partial cache windows are merged with fetched history.

3. **Answer and tool routing:** Use the standard budget unless the user explicitly selects a depth. Keep all
   configured safe reads directly reachable; concrete URLs supply optional relevance hints. In guild
   requests, reminder and cross-channel tools are proposal-only capabilities; prompt wording never grants a write.

4. **Model turn:** The selected foreground model can answer or call one or more tools. `deep_research` is a normal
   model-callable meta-tool, not a regex-forced prepass. It uses the economy provider/model to plan two to four
   focused queries, searches and extracts concurrently, and reduces web evidence. Quotes, transcripts, calculations,
   and supplied pages go through their own tools in the outer loop.

5. **Tool execution:** Validate calls again, run independent calls concurrently, and return typed outcomes with
   status, latency, retryability, metrics, provenance, and auxiliary usage. Action calls only create an exact,
   server-rendered proposal. The same user must run `/confirm` in the same guild/channel before a short-lived,
   single-use capability executes it; channel permissions and dynamic conditions are rechecked at execution.

6. **Evidence and bounded continuation:** Normalize successful outcomes into stable evidence IDs. Reject invented
   URLs/citations, append a canonical source list, reject duplicate calls, and honor whole-request budgets.
   Quote verification, watchlist completeness, and citation defects are collected into one answer-repair turn.
   Duplicate calls and empty output each retain one bounded correction; all work shares the same deadline.

7. **Finalization and telemetry:** If the loop exhausts its budget, run one tools-disabled final pass. Queue the
   ordered trace, usage, stop reason, and tool outcomes to a bounded background writer so persistence does not delay
   the visible reply.

Background memory extraction runs after the user-facing reply through a bounded 64-entry FIFO queue and one worker,
so optional memory work does not extend normal response latency or fan out into concurrent model calls during a
burst. The worker uses `OPENAI_MEMORY_MODEL`; when that variable is unset it inherits `OPENAI_EFFICIENCY_MODEL`.
The queue is intentionally in-process; pending optional jobs are discarded during shutdown rather than delaying a
restart or adding a durable job table.

Completed background jobs release their payloads before waiting for the next job. The existing reminder-poll
tick also expires in-memory response diagnostics during idle periods; archived bad-bot reports are unchanged.
Embedding responses use explicit base64 with standard-library float32 decoding, keeping NumPy/OpenBLAS out
of the main process's embedding path while retaining NumPy for the isolated calculation tool.
Threaded HTTP tools share one lazily initialized TLS trust store, including during simultaneous first requests.
For PostgreSQL, `DATABASE_POOL_SIZE` defaults to 2 retained connections and `DATABASE_MAX_OVERFLOW` to 13
temporary overflow connections, preserving the previous 15-connection burst ceiling. Extra connections close
as they return to the full pool; burst traffic may therefore reconnect more often.

Successful tool runs can record generalized procedural candidates in a bounded background queue. Repetition alone
never activates them: execution success is not proof of answer quality. Only explicitly validated rows are eligible
for retrieval; legacy automatically promoted rows remain stored but are excluded. Negative feedback demotes a
validated procedure. There is no automatic positive-feedback promotion or new approval workflow in this change.

## Implementation Notes

### SQLite Migration

The current Python runtime supports a conservative file-backed SQLite mode and verified
copy/backup tooling. Production uses SQLite on Railway's persistent `/data` volume,
with daily verified snapshots in a separate private object-storage bucket. See
[SQLite migration](docs/sqlite-migration.md) for the verified cutover and restore procedure.
Use one bot replica. No language rewrite is required.
File-backed SQLite can use daily off-volume S3 backups: set `SQLITE_BACKUP_ENABLED=true`,
`SQLITE_BACKUP_ENDPOINT` (HTTPS), `SQLITE_BACKUP_BUCKET`, `SQLITE_BACKUP_ACCESS_KEY_ID`,
and `SQLITE_BACKUP_SECRET_ACCESS_KEY`. `SQLITE_BACKUP_REGION` defaults to `auto`,
`SQLITE_BACKUP_PREFIX` to `nycti/sqlite/production/`, and `SQLITE_BACKUP_RETENTION_DAYS`
to 30 (maximum snapshot age in days, 7-90 allowed). Keep one snapshot per UTC day
for the last seven days, then one per older calendar week for up to four weeks within
that age limit. New snapshots are independent gzip files; legacy raw backups still restore.
The Docker image includes the backup extra; local installs use
`pip install '.[backup]'`. Each upload is downloaded and checked before old managed snapshots
are pruned. The SDK runs in a disposable subprocess, not the idle bot. See the migration
guide for restore commands and the 24-hour recovery-point limit.
`NYCTI_MAINTENANCE_MODE=true` parks startup before opening the database or logging into
Discord for an intentional migration window. Set it back to `false` and redeploy to resume.
The [Python harness redesign proposal](docs/python-harness-redesign.md) prioritizes
short transactions, a headless request/result boundary, and better tool evidence;
it is not a second implementation or a change to current answer behavior.

### Maintenance

Run `python scripts/check_ci.py` for the same lint, type, compilation and test checks as GitHub CI.

The [maintenance loop](docs/maintenance.md) combines read-only incident triage, memory audits, realistic failure
replays, recent-change review, and bounded latency experiments. It runs on demand, not on a schedule. Raw production
reports stay git-ignored; work produces findings or reviewable candidates, never automatic deployments. Paid experiments require an explicit
budget in `docs/maintenance-policy.json` (disabled by default).

### Bounded execution

For live resource inspection without a restart, an authorized Railway shell can run
`python -m nycti.resource_profile --pid 1`. This requests a numeric-only `resource_profile` log snapshot of
process/container RAM, thread count, optional imports, cache/queue occupancy and DB pool counts. It does not
force GC, call models or dump content. Requests have a 15-second cooldown; see [maintenance](docs/maintenance.md).
`RESOURCE_PROFILE_INTERVAL_SECONDS` defaults to 300: the existing reminder-poll tick emits a compact numeric
`resource_sample` log and keeps the last 120 samples in RAM. Set it to 0 for on-demand-only profiling, or
60-3600 for a different interval (actual cadence is limited by the reminder-poll interval). On-demand profiles
include sampled peak/growth summaries, separate tracked-idle trends, recent samples, executor/FD/CPU counters,
and native allocator statistics where available. Sampling makes no database or model calls.
`IO_MAX_WORKERS=0` preserves Python's default blocking-I/O pool. Values 1-32 opt into a startup-only
limit for `to_thread` work and DNS. Smaller pools may retain less native/thread memory but queue parallel
quotes/searches. Compare idle RSS, executor occupancy and tool latency before enabling a lower limit;
`scripts/benchmark_io_workers.py` provides a provider-free synthetic comparison, not an e2e forecast.
For temporary file/line allocation attribution, use the same CLI with `--trace start`, `--trace snapshot`,
and `--trace stop`. Tracing is off by default and stops automatically after ten minutes. It reports bounded
allocation deltas, not object contents, and cannot attribute allocations that predate activation. It adds
RAM/CPU overhead; monitored samples during tracing are labeled and excluded from normal idle-RSS trends.

`AgentRun` owns model-turn, weighted tool-cost, deep-research, correction, continuation, and timeout budgets. The orchestrator has
explicit stop reasons for final text, duplicate calls, empty turns, exhausted budgets, deadlines, and provider
failures.
Foreground provider attempts retain the provider's wall-time limit (currently 30 seconds) within the
remaining turn budget, leaving any remaining time for configured failover. Deep-research timeouts are
separate. Cancelled turns retain elapsed-time diagnostics without triggering recovery calls.

### Typed tool boundary

Each `ToolSpec` defines the native schema, handler, timeout, and recovery guidance. Runtime capability checks remove
only tools whose provider or request context is unavailable. Exact argument signatures prevent repeated calls
without blocking materially different follow-up research. The current catalog is small enough to keep every safe
read directly available. There is no deferred-discovery tier.

### Web research

The model can call `deep_research` for a complex web question. The configured fallback model plans two to four
queries and reduces gathered evidence; without it, the memory/efficiency model handles those calls. Tavily searches
and extracts sources concurrently. The tool accepts only `question` and optional `focus`; it never invokes quote,
transcript, Python, or other specialized tools internally. Those remain directly available to the outer model.
Research is limited to one weighted call per run and two concurrent calls across the bot.

### Memory visibility and retrieval

Memory is tiered: the system prompt supplies fixed behavior, small per-user and per-guild snapshots provide stable
core continuity, query-specific retrieval supplies the topical working set, and typed database rows remain the
durable source of truth. Core snapshots favor explicit, corrected, pinned, reinforced, and stable facts; ordinary
plans, episodes, and typed watchlists stay out of the always-on cache. Labeled inside jokes, catchphrases, server
conventions, and learned emoji meanings may remain in the bounded guild cache; other lore uses topical retrieval.
Snapshot eviction never deletes a source row, so hybrid semantic/lexical retrieval can still recover it when relevant.
Until explicitly configured, the default quote basket combines the user's typed personal symbols and guild defaults.
The `watchlist` tool reads, adds, removes, replaces, clears (replace with an empty list), or resets that user's list.
Edits require memory opt-in, commit immediately, and return a confirmed receipt; a replacement becomes the exact
default list, overriding inherited defaults. Reset restores inheritance. Lists are capped at 40 symbols, never
silently truncated, and are scoped to the authenticated caller. Optional background extraction is not the save path.
For simple price updates, `market_report` reads this saved list or an explicit subset and fetches quotes with at most
ten symbols concurrently. It renders exact prices, session/change bases, red/green indicators and unavailable rows
directly, avoiding a synthesis call. Timestamps remain in tool evidence and diagnostics, but are hidden in displayed
reports. It supports latest, regular, premarket, after-hours and
overnight requests; missing requested-session data is explicit. The same tool supports compact text
`performance`, `drawdown`, and `valuation` views for an explicit or saved basket of up to 20 symbols.
Performance uses daily closes across a calendar week/month/quarter/half-year/YTD/year range, not total return;
drawdown compares the latest daily close with the high in that range, never a claimed all-time peak.
History reuses the bounded Twelve Data/Yahoo recovery path, with unavailable rows for missing comparison dates.
Valuation ranks only the requested basket within each currency, not an inferred global top ten.
Interpretation, global company discovery, and catalysts still use research.
Follow-ups retain the referenced list and session; asking to list a watchlist alone does not fetch live prices.
Tool-loop evidence keeps the original results for diagnostics and citation checks. The model-facing copy
references exact repeated read-result blocks and refreshes one bounded source ledger instead of stacking
ledgers each round; distinct facts and errors remain intact. Compaction savings are recorded in run metrics.
Private rows are eligible only for their owner's snapshot, and guild snapshots accept only opted-in `guild_shared`
or `lore` rows. Automatic extraction writes durable facts; it does not independently rewrite a prose profile.
Existing profile notes remain viewable/clearable, and `/memory profile_text:<note>` explicitly replaces a note after
opt-in and safety checks. Snapshots and consolidated overviews derive from durable memory rows.

Automatically extracted personal facts remain `private` and readable only by their owner. Explicit future
server defaults, such as a shared market-report watchlist, may be stored as `guild_shared`; explicitly stated
server-wide conventions or recurring lore may be stored as `lore`. The local policy never auto-shares ordinary
personal preferences, plans, profiles, holdings, or sensitive facts. An owner can still use
`/memory memory_id:<id> visibility:<scope>` to mark a memory `guild_shared` or `lore`; both shared scopes are readable
only inside that memory's guild.
The database remains the source of truth. Durable memories carry typed subject/predicate/value fields, fact/episode/
working/lore/summary layers, validity dates, lifecycle status, reinforcement counts, supersession links, and bounded
entity relationships. Repeated facts reinforce confidence; changed or explicitly retracted facts end the previous
version instead of leaving conflicting active rows. Explicit temporary memory expires automatically.
When a user explicitly corrects a reported Nycti mistake, the correction may pass through the same safety and
durability classifier even if its wording is short. The prior bot claim is never treated as evidence, and generic
complaints, live prices, schedules, financial details, and other transient corrections remain excluded.
Explicit explanations of existing custom emoji usage are stored as typed guild lore keyed by emoji name. Nycti can
then use the learned `:code:` when it fits; output rendering resolves any available guild emoji instead of relying on
a hardcoded allowlist. A bare emoji reaction is not enough evidence to infer a meaning.
Nycti also discovers custom emoji IDs/names from human messages without an LLM call or retaining the message.
The persistent guild catalog is bounded to 200 observed emojis and 100 alias overrides; only usable local emojis
are rendered. Known aliases tolerate a missing closing colon, and stale native IDs resolve to known server emojis.
Use `/emoji action:list` to inspect the catalog, or `action:override emoji:<custom emoji> alias:<name>` to correct a
mapping (Manage Server required). `action:delete alias:<name>` removes only the override. To copy an external emoji,
use `/emoji action:import emoji:<custom emoji>` and then `/confirm`; `alias` optionally chooses its server name.
Manual imports require Create/Manage Expressions for both the requester and bot, preserve animation, and never
delete emojis to free slots.

Nycti also maintains a **20-slot popular-emoji pool** in `DISCORD_GUILD_ID` (`EMOJI_AUTO_IMPORT_LIMIT=20`, range 0-20).
This is a deliberately pre-authorized exception to `/confirm`, limited to this pool. `0` disables automatic server
changes. Two uses by any member in public channels (messages or custom-emoji reactions) qualify for an image-safety
check; no inferred meaning is required to import a safe image. Usage counters persist across restarts, and repeated
delivery of a message or toggling the same reaction does not inflate counts. When full, a newcomer must have over twice the decayed popularity of
an unpinned pool emoji unused for seven days. Rotation is limited to once per day. Only recorded auto-imports still
owned by Nycti and not manually renamed or role-restricted can be deleted; manual/server emojis are never candidates.
An uncertain upload reserves its slot instead of retrying and risking duplicates; `/emoji action:info` shows it.

On startup, a one-time seven-day backfill seeds emoji-use counts from up to six public text channels, at most
300 messages per channel. It checks at most 30 custom-reaction lists (up to ten users each), excluding bot users.
Only emoji metadata, conservative count floors and deduplication hashes persist, never message text. The scan
does not bypass image-safety checks or the shared daily model budget, and skips existing emoji names before paying
for image checks. Completion is checkpointed across restarts; `/emoji action:backfill` lets admins repeat the bounded
scan at most once per hour without adding duplicate counts. Capped/error scans are reported explicitly.

`EMOJI_LEARNING_ENABLED=true` enables context + image assessments using `OPENAI_VISION_MODEL`, at most four per
server per day shared between image safety and meaning learning, with no extra calls in normal reply generation.
Meaning learning separately requires three distinct context examples spanning at least a minute; one person's
usage is enough. Empty reactions and repeated captions count toward popularity without displacing distinct
examples. Raw reaction events count even for uncached messages, but only cached human-authored text is used
as reaction context. No configured vision model means no automatic
learning/import. Context samples live only in a bounded, expiring RAM window; durable data is limited to usage
metadata and short generic meanings that pass both local safety checks and model judgment. Image-only guesses,
low-confidence meanings, and personal/sensitive details are rejected. Image safety does not invent a meaning when
context is missing. Inferred meanings are labeled tentative in
the prompt; direct user explanations take precedence. Disabling learning stops automatic imports/rotation too.

Admins can use `/emoji action:pin|unpin` to control rotation, `block|unblock` to control usage and automatic import,
or `meaning emoji:<emoji> meaning:<short description>` to validate and save a meaning override. `forget_meaning`
removes the hint and stops re-learning it until a new explicit meaning is saved. None of these controls delete an
emoji immediately. `/emoji action:info` shows meaning, ownership and control flags.

Explicit stable stock-ticker interests are stored as separate private facts per user and symbol. This lets one user
follow several tickers without overwriting another user's interests, while holdings, transactions, position sizes,
cost basis, balances, and inferred symbols remain excluded. Explicit shared market-report tickers use separately
keyed guild-visible facts so later additions do not erase the rest of the server list. Active ticker facts are also
materialized into a dedicated prompt block, so snapshot eviction cannot silently remove a required watchlist member.

Retrieval enforces requester, owner, guild, and visibility constraints in the database query and again before
returning results. It combines semantic, lexical, entity, recency, confidence-decay, and reinforcement signals,
diversifies layers, and chooses a 2-to-configured-limit context budget from the request. The opted-in caller's compact
profile and a cheap lexical memory lookup are available on every reply; semantic retrieval is added only when the
request benefits from it, and the model can use `memory_search` for deeper recall. Historical rows are excluded unless
the prompt asks about prior state. Background prefetch combines caller-private matches with labeled same-guild
shared/lore matches. Individual memories are capped at 320 characters, source excerpts at 600 characters, and the
personal profile at 1,600 characters. A cooldown-bound background consolidator considers up to 24 recent durable
facts and can add one derived overview while retaining its source fact IDs; it never runs on the foreground reply path.
Periodic maintenance also removes deterministically sensitive legacy rows and profile lines, fills missing lifecycle
metadata, and converts legacy market-report prose into canonical ticker rows. It uses existing typed symbols to
repair an unambiguous adjacent transposition and observed Discord member names to reject accidental person-as-ticker
matches unless the source explicitly used `$SYMBOL`.

Procedural memory is guild-scoped and stores only a generalized task pattern, bounded steps, generic match terms,
tool names, and success/failure counters. It never stores the original prompt, answer, or evidence payload. Selection
uses a short-lived guild cache and local lexical scoring, so only cold lookups touch the database and no foreground
embedding or model call is added.
Repeated execution updates candidate counters, not validation status; explicit negative feedback removes a validated
procedure from active use. Validation must come from reviewed feedback or benchmark evidence, not the model itself.

### Provider resilience

`OpenAIClient` supports OpenAI-compatible providers through explicit capability and error policies. It handles
explicit token parameters, fallback models, cooldown circuit breakers, and transient failures. Tools and context
remain intact across provider fallback. There are no tool-stripping, compact-prompt rescue, inline/XML execution,
or token-field probing paths. An invalid native schema is reported as an error, not retried as an unrelated plain chat.

GPT-6.1 Terra uses Responses for chat, images and tools with `OPENAI_REASONING_EFFORT=high`.
Set `OPENAI_CHAT_MODEL` and `OPENAI_VISION_MODEL` to `gpt-6.1-terra` to use it for both workloads.
The separately configured provider fallback is unchanged. Treat this model as paid unless your account's
data-sharing allowance explicitly includes it; application token budgets do not grant free tokens.

For stateless OpenAI Responses calls, Nycti requests encrypted reasoning state, replays complete response items
across tool and continuation turns, distinguishes hidden reasoning from visible output tokens, and handles refusal,
incomplete, and API-level failure states before marking a provider attempt healthy.

### Observability

Each run receives a correlation ID. Nycti records ordered model, tool, and finalization steps with:

- requested and active models
- provider attempts and recovery paths
- prompt, completion, and total tokens
- tool argument hashes, status, latency, and provenance
- stop reason and end-to-end timing

`/logs` renders compact summaries, while per-message debug mode exposes the detailed agent trace. Context profiles
separate Discord history, reply/link resolution, member writes, memory-state reads, embeddings, retrieval, and prompt
formatting so a production smoke test can be attributed to the blocking phase rather than one overlapping total.
Provider debug spans separate SDK request time (including network, SDK retries, and decoding) from local response
parsing. These are parts of model-call time, not extra E2E phases; they do not measure server-only inference time.
Replying `bad bot` directly, reacting with thumbs-down, or using Report on a failed answer posts a redacted
replay bundle to the configured debug channel. Exact replies are eligible for up to 24 hours.
Users can also describe a concrete problem naturally; for 15 minutes Nycti can call `report_issue`, archive its latest
response, and continue with the correction. Bundles contain the original bounded prompt context, tool results,
response, metrics, and correlated run steps. These snapshots stay only in the bot's 24-entry in-memory cache by
default. If
`PERSIST_BAD_BOT_DIAGNOSTICS=true`, Nycti writes a redacted, expiring snapshot immediately after each response—
before anyone submits feedback—so either feedback path can survive a restart. Persistent rows include bounded
conversation and tool-result text, carry a 24-hour expiry, and are removed on startup and subsequent
diagnostic reads/writes after expiry. Submitted or self-reported bundles are archived in the database without an expiry
before Nycti tries to post them to Discord's debug channel.

Production feedback now lives in SQLite, not the retained Postgres archive. `/logs` and
Discord feedback behavior are unchanged. The PostgreSQL-only `scripts/read_bad_bot_feedback.py`
is a legacy helper; do not use the old Postgres service to inspect current incidents.
See [maintenance access](docs/maintenance.md) for live SQLite access and private backup inspection.

After two seconds Nycti shows a one-line status with an available server emoji, activity and elapsed time.
It becomes the final reply, including attachments. Vision uses current, replied-to and linked images;
an explicit visual callback can select the most recent image otherwise.
Anyone who can see a reply can use its buttons until the snapshot expires. Refresh posts the updated report
to the channel. Other results, errors, and cooldown notices are private to whoever clicks.
Retries check linked-channel access as the clicker. Each market button has its own per-person repeat cooldown.
Refresh reuses the exact market basket; Performance and Drawdown default to one month. Research can show
sources or dig deeper. Long answers can be summarized, and retries cannot repeat writes.
`/cancel` stops the caller's active
request, while `/depth mode:quick|grounded|deep|auto` controls the quality/latency profile.

### Evaluation

The test harness uses fake model turns and tool outcomes to replay direct answers, multi-tool flows, duplicate
calls, partial failures, empty responses, finalization, and continuation.

`benchmarks/routing_cases.json` is a labeled routing regression corpus covering prior freshness misses, false
positives, multilingual prompts, memory/deep-research promotion, and novel product/version wording. The evaluator
measures exposure, promotion and call misses, latency, and grounded-answer citation quality. Runtime telemetry also
preserves unavailable promotions, distinguishes unrelated calls from useful grounding, and marks expected answers
that produced no evidence instead of silently leaving them unscored.

The built-in slash-command evaluation commands cover deterministic regression checks and production canaries:

- `/benchmark suite`: run the short-prompt real-model suite against pinned fixture tools by default, or opt into
  changing production canaries; every attempt gets a compact database record and failures retain a bounded,
  redacted replay trace for 90 days
- `/benchmark failures`: list recent failed/error attempts, with `/benchmark trace` available to download one
  stored replay bundle

Focused cases now live in the same manifest suite: `fixture-earnings-comparison` preserves exact official-source
NVIDIA/AMD scoring, `fixture-channel-decision` covers ownership and open questions, and the
`canary-spacex-price` and `canary-semis-sector` cases exercise live listing and broad quote grounding.

The suite manifest lives in `benchmarks/live_cases.json`; its prompts are capped at 120 characters and its primary
checks are deterministic. It covers every current read tool, private/shared/lore memory scopes, mixed-source
research, synthetic recent-channel and reply-chain scenarios, and explicit latency/turn/token budgets. Synthetic
Discord fixtures pass through the production context collector, so follow-ups, corrections, summaries, and topic
switches exercise the same bounded context assembly as a real message without reading production chat. Fixture mode
still runs the configured foreground LLM against a frozen clock and stable tool results. Canary mode uses live search,
extraction, finance, and research providers, grading grounded behavior rather than freezing volatile facts. Runs are
isolated from production profiles, aliases, history, memory writes, and state. They are manual and admin-only because
they spend real model tokens. `repeats` can expose flaky behavior, and each failed attempt is retained even if another
repetition passes.
Fixture cases can form ordered `scenario_id`/`scenario_turn` conversations that carry actual prior answers into the
next turn. Selecting a later turn includes its prerequisites. Optional `tool_fixtures` replay recorded arguments,
content, status, and provenance once per entry; unmatched calls return errors, never unrelated generic fixture data.
Feedback bundles expose recorded outcomes for manual curation into these fixtures. Remove private/run-specific data
and review the expected checks before checking a case into the manifest.
Every completed suite returns a downloadable Markdown batch report. If a long run outlives Discord's interaction
token, Nycti posts that report in the invoking channel instead. The checked-in `benchmarkresults.md` and
`benchmarkresult_traces.md` are point-in-time snapshots; runtime suites do not mutate the deployed checkout. Fixture
cases may include bounded synthetic profile or memory context to test ownership and recall through the normal agent
prompt without reading production user data.

The ordinary pytest suite never makes live model calls. It tests the manifest, runner, scorers, fixtures, persistence,
redaction, and command plumbing with scripted results; use `/benchmark suite` when you intentionally want production
LLM traffic.

For an isolated local run using configured environment credentials, run
`PYTHONPATH=src python scripts/run_live_benchmarks.py --mode fixtures`. It uses temporary SQLite state and refreshes the
checked-in result summary plus raw traces for every attempt without connecting to Discord or writing production data.
Reports include aggregate pass/check rates, average E2E, p50, p90, model turns, tool calls, and token use. Repeat
`--case-id CASE` for a focused group. `--model`, `--reasoning-effort`, and `--service-tier` support controlled A/B runs.

Capture a stable baseline with two or three repetitions, then gate later changes against it:

```bash
PYTHONPATH=src python scripts/run_live_benchmarks.py --mode fixtures --repeats 2 \
  --write-baseline benchmarks/benchmark_baseline.json
PYTHONPATH=src python scripts/run_live_benchmarks.py --mode fixtures --repeats 2 \
  --compare-baseline benchmarks/benchmark_baseline.json
```

The comparison rejects new failures, meaningful deterministic-score loss, case regressions, and average/p90 latency
growth above the configured tolerance. A manifest or selected-case mismatch is rejected instead of producing a false
comparison.

For a one-off production smoke test without posting in Discord, call the deployed agent through Railway:

```bash
PYTHONPATH=src railway run -s Nycticorax python3 -m nycti.smoke "Why did SNOW move today?"
```

The command injects the production Railway environment into the current checkout, uses temporary SQLite state, and
prints the answer, additive timings, and raw correlated agent steps as JSON. It does not require Railway SSH keys.

This keeps behavior changes measurable instead of relying only on subjective chat quality.

## Tooling

The current tool registry includes:

- Tavily web, image, and URL search/extraction
- Twelve Data quotes/recent history plus Yahoo extended-hours and annual price/distribution performance
- Delivered market reports retain a public structured receipt in existing response diagnostics: symbols,
  prices, sessions, timestamps, and comparison bases. Visible reply/history messages supply bounded receipt
  context for corrections; fresh updates fetch again rather than reuse recorded prices. No private prompts
  or memories are exposed. Receipts share diagnostic expiry; restart recovery requires
  `PERSIST_BAD_BOT_DIAGNOSTICS=true`. Without persistence, the existing bounded RAM cache still works.
- Yahoo quote-page data is shared across quote/report requests for up to 15 seconds (128-symbol LRU).
  Simultaneous requests for the same symbol share one fetch. Only parsed quote fields are retained;
  sessions are reselected against the current time and provider timestamps remain unchanged.
  Failed fetches are not cached. Chart fallback and annual/history queries are unchanged; no background polling.
- Chromium extraction for JavaScript-heavy pages
- YouTube transcript extraction and summarization
- bounded older Discord context retrieval
- restricted Python calculations and graph analysis (`math`, `statistics`, `numpy`, and `networkx` only)
- model-callable web research and requester-scoped memory search
- server-validated reminder and cross-channel-message proposals with `/confirm`

Nycti also supports multimodal context, selective long-term memory, compact user profiles, member/channel aliases,
table rendering, startup changelogs, and operational error reporting.

## Architecture

Discord, the smoke CLI, and benchmarks call `Agent.respond(AgentRequest)`. It returns an
`AgentReply` with the answer, completion status, stop reason, usage, ordered steps and public sources.
Only the Discord adapter handles invocation, delivery and post-delivery learning. Isolated replays
use synthetic speakers and supplied context; CLI runs use a temporary SQLite database.

- `src/nycti/runtime.py`: opens the database and provider pools once per process. Each Discord session gets a fresh agent and shared command services. Only live guild chats on the default model get a foreground provider session. Smoke runs use a temporary database.
- `src/nycti/chat/tool_flow.py`: one tool session per request owns the allowed tools, execution budget checks and result receipts.
- `src/nycti/discord/message_pipeline.py`: a Discord turn owns context, progress, delivery and diagnostics. Chat, buttons and benchmarks share a cancellable request slot per user and channel.
- `src/nycti/agent.py`: shared foreground request, context and image preparation, reply assembly
- `src/nycti/bot.py`: Discord trigger gate and reply lifecycle
- `src/nycti/chat/orchestrator.py`: one request-scoped turn engine. Only work turns can call tools.
  Recovery uses the reserved deadline; an optional continuation retains the usable draft on failure.
- `src/nycti/chat/tools/registry.py`: binds each handler to its typed payload, capability and execution budget.
  Define fields on the payload for both provider schemas and local validation; keep cross-field checks in the payload.
- `src/nycti/agent_trace.py`: projects ordered run steps into counters and the compact trace.
  Provider attempts are separate from logical model turns so retry time is not counted twice.
- `src/nycti/chat/run_state.py`: typed run, budget, exposure, correction, and outcome contracts
- `src/nycti/chat/execution_plan.py`: combines profile defaults, available tools and request restrictions into one model and budget decision. No extra model call.
- `src/nycti/chat/action_confirmation.py`: exact proposals and short-lived single-use capabilities
- `src/nycti/chat/tool_runner.py`: concurrent execution and typed outcomes
- `src/nycti/chat/tools/executor.py`: dispatches typed requests to domain functions. The action service owns
  confirmations and rechecks access before a write; the model never supplies the caller identity.
- `src/nycti/chat/deep_research.py`: bounded planning, parallel search, source selection and reduction
- `src/nycti/llm/`: provider adapters normalize turns before fallback, accounting and delivery
- `src/nycti/chat/run_telemetry.py`: buffered correlated run persistence
- `src/nycti/memory/`: selective extraction, hybrid retrieval, profiles and background writes. Consolidation rechecks cited facts before saving. Watchlist edits persist personal symbols only.
- `src/nycti/chat/context_session.py`: reads context in one transaction unless an embedding is needed. Releases the connection for provider calls and rechecks access afterwards.
- `src/nycti/memory/snapshot_store.py`: refreshes cached user and guild summaries within the caller's transaction.
- `src/nycti/market_data.py` and `market_analysis.py`: fetch and normalize prices and history. Text and image renderers consume immutable rows from `market_models.py` without querying providers.
- `src/nycti/procedures/`: candidate extraction, reinforcement, retrieval, feedback demotion, and retention
- `src/nycti/live_benchmarks.py`: short-prompt real-model suite, fixture tools, and deterministic scoring
- `src/nycti/live_benchmark_discord.py`: synthetic Discord state through the production context collector
- `src/nycti/live_benchmark_baseline.py`: aggregate quality/latency baselines and regression comparison
- `src/nycti/live_benchmark_storage.py`: expiring attempt summaries and redacted failure replay bundles
- `src/nycti/discord/`: slash commands and operational views

SQL stores durable state and telemetry (SQLite in production, PostgreSQL supported). The main tables cover settings, factual and procedural memories,
reminders, aliases, usage events, tool calls, agent steps, message timing samples, and live-benchmark attempts.

## Reliability Constraints

- Never invoke the LLM for every Discord message.
- Keep default context bounded and fetch older history only on demand.
- Never store raw channel history, secrets, credentials, or low-value chatter as memory.
- Never derive write authority from arbitrary prompt text; require an exact server proposal and `/confirm`.
- Keep optional extraction and consolidation off the foreground reply path.
- Track approximate usage and latency for every model call.

## Tests

```bash
python3 -m pip install -e '.[dev]'
PYTHONPATH=src python3 -m pytest tests/
```

Use pytest 9 for individual subtest failure reports. Related input variants share a test and use
named `subTest` cases. Keep independent behaviors and stateful workflows separately runnable.

The suite covers the control loop, provider policies, tool parsing and execution, context assembly, memory,
market/search integrations, Discord formatting, and benchmark scoring.

## Local Setup

Requirements: Python 3.11+, SQLite or PostgreSQL, and a Discord bot with Message Content Intent enabled.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python -m nycti.main
```

If you enable Chromium extraction, also run `pip install -e ".[browser]"` followed by
`python -m playwright install chromium`.

For Docker:

```bash
cp .env.example .env
docker compose up --build
```

Set the same long random PostgreSQL password in `POSTGRES_PASSWORD` and `DATABASE_URL` before starting Compose.
PostgreSQL is reachable only on the Compose network; the bot container runs as a non-root user with
`no-new-privileges`.

Configuration is documented in [`.env.example`](.env.example). At minimum, set the Discord token, database URL,
chat provider credentials, and chat model. Tavily, Twelve Data, embeddings, vision, browser extraction, and the
debug channel are optional integrations. `OPENAI_FALLBACK_API_KEY`, `OPENAI_FALLBACK_BASE_URL`, and
`OPENAI_FALLBACK_CHAT_MODEL` optionally route model calls to a separately authenticated provider after the primary
provider's retry and same-provider fallbacks are exhausted. `OPENAI_REASONING_EFFORT` controls supported
reasoning models; optional `OPENAI_QUICK_MODEL` and `OPENAI_DEEP_MODEL` route those answer profiles to dedicated
models. `OPENAI_SERVICE_TIER=fast` opts primary GPT-5.6 Responses calls into OpenAI Fast mode; leaving it blank uses
standard processing. `OPENAI_DAILY_TOKEN_BUDGETS` accepts comma-separated `model=token-limit` pairs; once a configured model's
daily budget is consumed, calls use `OPENAI_DAILY_TOKEN_FALLBACK_MODEL` with
`OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT` (high by default). `OPENAI_EFFICIENCY_MODEL` handles bounded
deep-research planning and evidence reduction when no
cross-provider fallback is configured; otherwise those calls use `OPENAI_FALLBACK_CHAT_MODEL` directly.
`OPENAI_EFFICIENCY_REASONING_EFFORT` can keep primary-provider efficiency calls lighter.
`OPENAI_MEMORY_MODEL` may select a separate slower or cheaper queued-memory model; if omitted, it inherits
`OPENAI_EFFICIENCY_MODEL` and then falls back to `gpt-4.1-nano`.
Memory depth is bounded by `MEMORY_RETRIEVAL_LIMIT` (6 by default, maximum 12).
`MEMORY_CONFIDENCE_HALF_LIFE_DAYS` controls ranking decay;
`MEMORY_CONSOLIDATION_MIN_MEMORIES` and `MEMORY_CONSOLIDATION_COOLDOWN_SECONDS` bound asynchronous overview
generation. `MEMORY_USER_SNAPSHOT_MAX_CHARS` and `MEMORY_GUILD_SNAPSHOT_MAX_CHARS` bound the always-available
warm memory caches materialized from active typed facts. Snapshot eviction affects prompt residency only; durable
facts remain in the database for hybrid retrieval. `MEMORY_RETENTION_NEVER_RETRIEVED_DAYS` and
`MEMORY_RETENTION_STALE_RETRIEVED_DAYS` set the base
cleanup windows. Durable facts, lore, summaries, and reinforced memories receive twice those windows, while expired
or superseded history uses the base window. These settings do not weaken visibility checks or enable memory for users
who opted out.
`PROCEDURAL_MEMORY_ENABLED` enables procedural candidate collection and retrieval of explicitly validated procedures;
it defaults to `true`. It does not enable automatic promotion. The removed `PROFILE_UPDATE_COOLDOWN_SECONDS`
setting is no longer used because automatic profile rewriting has been removed.

`PERSIST_BAD_BOT_DIAGNOSTICS` is `false` by default. Enabling it persists the bounded diagnostic content
described above before feedback is submitted; leave it disabled if restart-surviving feedback is not worth that
temporary storage tradeoff. Explicit `bad bot` feedback is always retained as a redacted diagnostic archive.

Discord invocation is configured with `DISCORD_INVOCATION_MODES`, a comma-separated combination of
`mention_reply`, `explicit_name`, and `ambient`. The default is `mention_reply`. `explicit_name` recognizes only a
leading direct address using `DISCORD_INVOCATION_NAME`; it does not remove later uses of the name from the prompt.
`ambient` requires `DISCORD_AMBIENT_CHANNEL_IDS`; after deterministic scope and rate gates, a bounded
`OPENAI_EFFICIENCY_MODEL` classifier decides whether a message is a standalone assistant-suitable question/request.
It is subject to `DISCORD_AMBIENT_COOLDOWN_SECONDS` per user and channel. Bots, DMs, other guilds, replies to people,
and messages mentioning another member fail closed. For example:

```dotenv
DISCORD_INVOCATION_MODES=mention_reply,explicit_name,ambient
DISCORD_INVOCATION_NAME=Nycti
DISCORD_AMBIENT_CHANNEL_IDS=123456789012345678,234567890123456789
DISCORD_AMBIENT_COOLDOWN_SECONDS=30
```

### Optional Claude foreground chat

Keep `ANTHROPIC_CHAT_PROFILE` blank to disable. Set `ANTHROPIC_API_KEY` and
`ANTHROPIC_CREDIT` (whole monthly dollars, e.g. 200), then select
`opus-medium` or `fable-low-fast`. Enabling sends ordinary guild text chat,
including selected context and tool results, to Anthropic. Image input, isolated
benchmarks and background work stay on their existing routes.

Both profiles share one persistent 32-day spending window at 90% of the configured
credit. Each request reserves estimated input plus maximum output cost, then
settles against returned usage. Ambiguous failures retain the hold. On insufficient
budget or provider failure, the rest of that conversation uses the original
OpenAI and fallback chain. This is a local estimate, not an organization balance:
other projects, previously spent credit, provider price changes and stale database
restores are not covered. Set a dedicated workspace spend limit as a backstop.

## Useful Commands

- `/benchmark suite [mode:<fixtures|canaries|all>] [case_id] [repeats:<1-3>]`: run real-LLM evaluations
- `/benchmark failures [limit]`: list recent failed or errored live evaluations
- `/benchmark trace failure_id:<id>`: download a stored redacted failure trace
- `/depth`: inspect or set automatic, quick, grounded, or deep answer routing
- `/cancel`: cancel your active request in the current channel
- `/logs`: inspect model, token, tool, and timing summaries
- `/show debug:true`: attach the detailed trace to your replies
- `/memories` and `/memory`: inspect or manage selective memory
- `/confirm`: execute one exact, unexpired action proposal
- `/reminders`: inspect pending reminders
- `/channel` and `/nickname`: manage server-specific aliases

See `/help` in Discord for the complete command list.
