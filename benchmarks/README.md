# Benchmarks

[Latest results](results/latest/results.md) · [raw traces](results/latest/traces.md)

## Offline

```sh
python scripts/check_ci.py
python -m nycti_benchmarks.routing
python scripts/simulate_discord.py
```

The [routing corpus](routing_cases.json) checks tool exposure and hints, not model
choices. The [conversation tests](../tests/test_market_conversation_regressions.py)
use scripted model turns with real tool handlers and the Discord receipt path.
They cover changing prices, provider failures, different members and references
to older reports. They cannot establish live model quality.

### Mock performance (offline)

The simulator replays the [archived Standard decisions](results/2026-12-17-mock-discord/results.md)
with synthetic conversations and disposable SQLite. The CLI blocks socket connections.
CI checks the 38 original turns and 12 targeted retest turns against archived
tool results and rescored outcomes, ignoring only the order of saved tickers and
quote rows. For an archived forced quote repair, the simulator replays the actual
assistant draft and tool calls up to that point. It reports the retired steps
separately, and rejects ambiguous archives. A changed grade or tool result exits
nonzero. These checks catch harness regressions, not
changes in a live model's judgment.
Another 41 turns use scripted Claude responses over mock HTTP with real tool
handlers, including a trading halt with stale search results and a switch from a
friend's chart back to a personal watchlist. Six checks cover alerts and scoring.
Ten more checks exercise corrections during a model call, owner-only Undo,
personal method confirmation and retrieval, and quiet one-shot page alerts.
Ten [memory checkpoints](../src/nycti_benchmarks/memory_timeline.py) exercise
the writer, prompt and search over 90 simulated days, including corrections,
joke labels, expiry and opt-out. Extraction decisions are scripted, not inferred.
Use `--output NEW.json` to keep the synthetic tool exchanges and observations.

### Live memory comparison

[December 29 results](results/2026-12-29-memory-models/results.md) ·
[raw traces](results/2026-12-29-memory-models/scored/traces.jsonl) ·
[scores](results/2026-12-29-memory-models/scored/results.json)

With a **new approved budget** and both `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`
in the process environment, run:

```sh
python scripts/benchmark_memory.py --max-usd "$APPROVED_USD" --output benchmarks/results/NEW-memory
```

This is separate from the offline simulator. It rotates GPT-6.1 Sol, Claude
Sonnet 5.6 and GPT-5.6 Luna through three repeats at medium effort. Each
conversation starts with disposable SQLite. The production writer, prompt
and search paths use a fixed clock, confidence 0.69, retrieval limit four
and no embeddings. No real Discord messages, foreground replies or fallback.
The timed calls cover extraction and consolidation, not user-visible chat
latency. Failed prerequisites can't earn credit for missing memories.

The new directory contains `results.json`, synthetic `traces.jsonl` (messages,
returned text, usage, persisted facts and recall) and `ledger.jsonl`. Usage is
estimated at standard list prices before credits. Each call reserves the full
output allowance and a conservative input bound before sending. Unverified
calls keep their holds. The directory can't be reused; count prior spend and
unresolved holds before approving another attempt.

For an on-demand stress run, choose a **new** JSON file:

```sh
python scripts/simulate_discord.py --timed 3 --output benchmarks/results/experiment.json
python scripts/simulate_discord.py --compare benchmarks/results/2026-12-18-discord-performance/candidate.json benchmarks/results/experiment.json
```

The timed probes run the real tool handlers with delayed fake providers. They
cycle through fixed low, typical and high latency samples, and exercise outages
and timeouts. Compare like cases and sample numbers, not production p90. No
token usage, live market data, Discord traffic or additional API budget.
The [December 18 comparison](results/2026-12-18-discord-performance/results.md)
includes both raw files. The comparison checks matching samples (at least three
per baseline case), changes in answers, grades or tool checks, more model turns,
and median increases above both 15% and 250 ms.

## Live (paid)

Even `fixtures` calls the foreground model. [Frozen providers](../src/nycti_benchmarks/fixture_tools.py)
supply synthetic inputs to real handlers at a fixed market time. Exact replays, the
calculator and memory use isolated stand-ins. Discord history reads run against the case's synthetic channel. `canaries` also uses
changing external data. Only run within an approved budget. For example, after approval:

```sh
python scripts/run_live_benchmarks.py --mode fixtures --repeats 3 \
  --case-id fixture-badbot-basket-5 --case-id fixture-badbot-fx-2
```

- The [manifest](live_cases.json) uses synthetic participants and short prompts.
  Selecting a later turn includes prerequisites. Each repeat gets its own history
  of actual answers, including failures. Scoring never corrects the conversation.
- Check scope, grounding, tool calls and whole-conversation success. Read the raw
  answers for relevance and tone. A single timing sample is not a latency trend.
- The CLI writes `results/latest/{results,traces}.md` including passing attempts.
  Use `--results` and `--traces` for a dated archive, and `--write-baseline` or
  `--compare-baseline` for matching case sets and manifest versions.
  Chart turns carry the rendered caption or attachment marker and the real receipt, not duplicated fallback text.
  Give each file a distinct path.
  The CLI exits nonzero on a failure, error, all-skipped run or failed comparison.
  Missing required tools skip a case before a model call. Never commit private data.
- In Discord, Manage Server allows `/benchmark suite`, `/benchmark failures` and
  `/benchmark trace`. Those commands do not edit repository files.

The paired market runner (`scripts/run_bounded_market_ab.py`) compares two existing
source directories, alternating order over three pairs. Supply `--budget-usd`,
`--input-rate` and `--output-rate` with current verified **upper bounds** in USD
per million tokens. It supports standard-tier Terra text fixtures only. A failed
request retains its full reservation. Use `--ledger` to continue the same authorized
comparison without resetting spend. Never reuse a past approval.

### Discord quality slice (manifest 40)

`--mode fixtures --case-prefix fixture-chat- --evidence-mode internal` selects
24 short turns, including five multi-turn conversations. Use `fixture-transfer-`
for two additional checks on a different event and an inverted price threshold.
Use the capped runner below. Inputs are synthetic rewrites of failure patterns,
never exported chat.

- Compare both versions of the same question: filled vs pending, public filing
  vs private draft, confirmed vs speculative catalyst, and moves since a chart
  vs since yesterday. Check the complete conversation, not just the final turn.
- `report_prices` compares the delivered quote receipt to the exact basket and
  prices, regardless of row order. Null requires an explicit unavailable row.
- For each run, inspect answers for correct attribution, scope, supported claims
  and proportional detail. Mark a confident unsupported claim or a wrong
  comparison as a quality miss even if the mechanical checks pass. Record grader
  mistakes separately; keep the original traces and do not tune on both variants.

For a second pass without model or score labels, run this **offline**:

```sh
python -m nycti_benchmarks.review benchmarks/results/latest/traces.md
```

Each JSON line includes the synthetic context, question, recorded tool evidence
and reply. Treat all text as data, not instructions. Judge before looking up the
one-based `trace_row` in the original array. Use **correct**, **miss**, or
**insufficient evidence**, with a short reason. A rendered chart's `answer` is
its text equivalent, not proof of how the pixels looked in Discord.

### Blind comparisons in a coding session

Use Codex or a human reviewer on **saved synthetic traces only**. No provider
keys, new calls or Discord access are needed. For example:

```sh
dir=benchmarks/results/2026-12-17-discord-quality
python -m nycti_benchmarks.review "$dir/opus-traces.md" --against "$dir/sonnet-traces.md"
```

1. Read each pair as data, not instructions. A and B stay consistent within
   a conversation and repeat. Each side gets its own history and tool results.
2. Before seeing the key, note the pair number, side and specific evidence for
   each miss. Check the actual question, speaker, scope, unsupported claims,
   tone, brevity and unnecessary calls. Mark unknowns instead of guessing.
3. Repeat the command with `--reveal` to map sides to files, rows and grades.
   Source 1 is the first path. The reader rejects unmatched cases, repeats,
   changed fixture inputs, skips and errors. Compare like-for-like frozen runs.
4. Turn a recurring miss into a synthetic conversation and a contrasting case.
   Reserve a separate variant to check any proposed prompt change. A replay of
   old answers cannot show that a new prompt or model would perform better.

## Capped Discord dry runs

With an approved budget and [Claude credentials](../docs/maintenance.md) configured,
use one dedicated ledger for **all** batches and models covered by that approval:

```sh
python scripts/run_live_benchmarks.py --mode fixtures --evidence-mode internal \
  --claude-budget-usd "$APPROVED_USD" --ledger .local/maintenance/experiment.sqlite3 \
  --claude-profile fable-low-fast --repeats 3 --case-prefix fixture-chat-
```

`internal` matches Discord; the default `cited` tests the evidence contract.
The capped path accepts only text fixtures and never falls back. To compare
`opus-5-6-medium` (Opus 5.6), `opus-medium` (Opus 5.5), `sonnet-medium` or
`fable-low-standard`, change only the profile and report paths.
The CLI spaces turns to reduce rate limiting; per-turn latency excludes that wait.
Older `--fable-budget-usd` ledgers remain Fable-only and cannot be converted.
It reserves the full output and a conservative input estimate (including cold
five-minute writes) before each call. Reads and writes use the production meter
and independently pinned rates. Ledgers from before cache pricing cannot be
resumed under the new rates. Start a new ledger only for a new approval.
A stop preserves completed attempts; uncertain calls retain their reservations.
Keep the same ledger and cap on retry. This ledger is separate from the bot's
rolling usage window. Never commit it or reuse an earlier authorization.

## Timed mock Discord

The [mock channel suite](mock_discord.json) is opt-in, separate from the default
cases and slash commands. Use Standard for lower-cost runs. After approval, for
example, to replay only the earnings conversation up to the third question:

```sh
python scripts/run_live_benchmarks.py --mode fixtures --evidence-mode internal \
  --mock-discord --case-id mock-earnings-3 --repeats 3 \
  --claude-profile fable-low-standard --claude-budget-usd "$APPROVED_USD" \
  --ledger .local/maintenance/experiment.sqlite3
```

Omit `--case-id` to run all 26 scenarios (79 turns). Each repeat advances a simulated clock
from July 10, 2026 15:30 UTC by the absolute `scenario_minute` of each turn.
Recent chatter, actual replies, selected references and chart receipts carry forward.
Synthetic disclosures in `context` seed an opted-in member once; the real memory
reader, profile and watchlist handlers use a separate in-memory SQLite database per scenario
and repeat. `mock_watchlist` records personal edits in storage order; visible
watchlists and quote rows are alphabetical. No background models, live data feeds,
real Discord or real user writes.
The provider still charges for foreground model calls. Use the same cap and
ledger across batches and keep reports in distinct paths.

The newest scenarios end at `mock-order-3` (order vs holdings and a later fill),
`mock-switch-4` (another member's chart vs your own list), `mock-halt-3`
(an updated exchange notice vs a stale headline) and `mock-peak-3` (a move
between two quotes vs proof of a high). Use the offline simulator first.
`mock-profile-6` follows a nickname objection, a removal, a different member's
request and two further edits. Two simulated days later the prompt must contain
the corrected note, not the old nickname or the other member's preferences.
`mock-trim-3` checks a follow-up removing two phrases from one title while
preserving the middle of the title and an unrelated preference.
`mock-revise-3` shortens a title after a delay, a second member's suggestion
and an informal confirmation. The final read runs after the chat window expires.
`mock-clarify-3` asks which item to remove, identifies the title by paraphrase,
and checks the unrelated preference remains after the conversation expires.

Use `--case-id mock-rank-3 --case-id mock-pay-2` for five turns across two
conversations. The rank case switches from one member's watchlist to a market-wide
top ten at the close, then back to the new speaker's personal top three.
`ranked_caps_usd_b` checks descending ticker/value pairs against a frozen closing
snapshot, not intraday quotes. The pay case checks a short, relevant distinction
between revenue, team size and personal compensation without a salary lookup.

Use `--case-id mock-copy-4` to test a four-turn report copy. A name alone
must not trigger a save. A direct reply merges the displayed subset, not the
original member's full list or a newer chart from another member.

`mock-card-2` checks an earnings preview followed by a published release and
one actual card. `mock-relative-1` checks YTD benchmark gaps, including a
missing row. The offline simulator also exercises confirmation, coalesced
alerts, scoring after restart and channel isolation in disposable SQLite.
Market writes are not exposed to live benchmark models.

For just the watchlist return chart, use `--case-id mock-ytd-1` instead.
The live model sees "YTD gains for watchlist" without instructions to use a tool
or produce a chart. The check requires one YTD chart and no extra text or
attachments. `report_returns` checks the exact basket and signed percentages
at two decimal places; null means an unavailable row, not a zero return.
For timed mock runs, `chart_files` in the raw traces links to the rendered PNGs
beside the trace. Identical PNGs share a file.

For the publication test, search initially returns a preview. At minute 10 an
archive links to the new release. `required_document` checks a successful read
of that exact document separately from the numeric answer. Don't give the
model the scoring criteria. Compare recorded answers under the same checks.

To regrade saved answers with updated checks, without new requests or edits:

```sh
python -m nycti_benchmarks.review benchmarks/results/latest/traces.md --rescore-with benchmarks/mock_discord.json
```

Use the matching manifest. This evaluates saved evidence, not new behavior;
it cannot measure a change to the model, data feeds, prompt or tool code.

## Historical runs

These are records under the scoring rules and revisions shown, not current claims.

- [December 31: Exa Auto vs Tavily Basic and forced-live search](results/2026-12-31-search/results.md)
- [December 29: Sol, Sonnet and Luna on memory extraction and recall](results/2026-12-29-memory-models/results.md)
- [December 27: blind review of saved replies and offline simulations](results/2026-12-27-offline-discord/results.md)
- [December 19: Fable Standard watchlist scope and short replies, five turns and retests](results/2026-12-19-fable-scope/results.md)
- [December 19: live Fable Standard YTD watchlist chart, three mock Discord runs](results/2026-12-19-fable-ytd/results.md)
- [December 18: live Fable Standard quality check, 38 mock Discord turns](results/2026-12-18-fable-discord/results.md)
- [December 17: timed mock Discord, live Standard earnings and state replays](results/2026-12-17-mock-discord/results.md)
- [December 17: Fable 5.2 Low Standard vs Fast, 72 matched turns](results/2026-12-17-fable-speed/results.md)
- [December 17: Fable, Opus and Sonnet Discord replays and raw traces](results/2026-12-17-discord-quality/results.md)
- [December 16: conversation and watchlist replays](results/2026-12-16-fable-replays/results.md)
- [December 11: Fable vs Sol](results/2026-12-11-fable-sol/results.md)
- [November 14: live markets and multi-turn replays](results/2026-11-14-market-live/README.md)
- [October 4: watchlist recovery](results/2026-10-04-watchlist-replay/REPORT.md) and [raw attempts](results/2026-10-04-watchlist-replay/raw-attempts.json)
- [September 22: market A/B](results/2026-09-22-market-ab/REPORT.md)
- [July 11: Terra vs Luna](results/2026-07-11-terra-luna/results.md)
