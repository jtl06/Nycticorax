# Benchmarks

[Latest results](results/latest/results.md) · [raw traces](results/latest/traces.md)

## Offline

```sh
python scripts/check_ci.py
python -m nycti_benchmarks.routing
```

The [routing corpus](routing_cases.json) checks tool exposure and hints, not model
choices. The [conversation tests](../tests/test_market_conversation_regressions.py)
use scripted model turns with real tool handlers and the Discord receipt path.
They cover changing prices, provider failures, different members and references
to older reports. They cannot establish live model quality.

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
  Version 36 adds conversation, style and chart-readback cases. Chart turns carry the rendered caption or attachment marker and the real receipt, not duplicated fallback text.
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

## Capped Discord dry runs

With an approved budget and the [Fable profile](../docs/maintenance.md) configured,
use one dedicated ledger for **all** batches covered by that approval:

```sh
python scripts/run_live_benchmarks.py --mode fixtures --evidence-mode internal \
  --fable-budget-usd "$APPROVED_USD" --ledger .local/maintenance/experiment.sqlite3 \
  --repeats 3 --case-id fixture-history-speaker --case-id fixture-history-miss \
  --case-id fixture-banter-depth-2 --case-id fixture-style-brief \
  --case-id fixture-style-depth --case-id fixture-report-readback-3
```

`internal` matches Discord; the default `cited` tests the evidence contract.
The capped path accepts only Fable Low Fast text fixtures and never falls back.
It reserves the full output and a conservative input estimate before each call.
A stop preserves completed attempts; uncertain calls retain their reservations.
Keep the same ledger and cap on retry. This ledger is separate from the bot's
rolling usage window. Never commit it or reuse an earlier authorization.

## Historical runs

These are records under the scoring rules and revisions shown, not current claims.

- [December 16: conversation and watchlist replays](results/2026-12-16-fable-replays/results.md)
- [December 11: Fable vs Sol](results/2026-12-11-fable-sol/results.md)
- [November 14: live markets and multi-turn replays](results/2026-11-14-market-live/README.md)
- [October 4: watchlist recovery](results/2026-10-04-watchlist-replay/REPORT.md) and [raw attempts](results/2026-10-04-watchlist-replay/raw-attempts.json)
- [September 22: market A/B](results/2026-09-22-market-ab/REPORT.md)
- [July 11: Terra vs Luna](results/2026-07-11-terra-luna/results.md)
