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
calculator, memory and Discord history use isolated stand-ins. `canaries` also uses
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
  Version 35 uses production handlers for frozen providers and tests unreadable pages without inventing results.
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

## Historical runs

These are records under the scoring rules and revisions shown, not current claims.

- [December 11: Fable vs Sol](results/2026-12-11-fable-sol/results.md)
- [November 14: live markets and multi-turn replays](results/2026-11-14-market-live/README.md)
- [October 4: watchlist recovery](results/2026-10-04-watchlist-replay/REPORT.md) and [raw attempts](results/2026-10-04-watchlist-replay/raw-attempts.json)
- [September 22: market A/B](results/2026-09-22-market-ab/REPORT.md)
- [July 11: Terra vs Luna](results/2026-07-11-terra-luna/results.md)
