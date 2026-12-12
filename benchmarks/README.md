# Benchmark Results

- [December 11 Fable Low Fast vs Sol Medium](results/2026-12-11-fable-sol/results.md):
  three paired repetitions with synthetic conversation context and a frozen watchlist.

- [November 14 live market run](results/2026-11-14-market-live/README.md):
  before/after nullable-tool fix, repeated conversations, real-provider canaries,
  accounted spend, and unabridged raw traces.
- [Latest results](results/latest/results.md) / [raw traces](results/latest/traces.md).

The November live run predates manifest version 31. Its failures are preserved,
not rescored using newer checks. Version 31 accepts successful typed market
reports for quote requests and supplies a canonical overnight watchlist fixture.

New offline conversation contracts execute the real market-report handler and
context/receipt pipeline with scripted model choices. They cover partial provider
failure/recovery, changing prices, different members, and an explicit reply to an
older report after intervening reports and chatter. They do not establish that
the live model chooses the correct tools; the same scenarios are available to the
live runner for a future separately authorized comparison.

Evidence compaction preserves raw outcomes and Responses reasoning/tool pairs.
Its repeated-source fixture checks a greater-than-two-thirds reduction in tool
message characters across six rounds; this is not a measured production latency
or token reduction. No additional paid API run was made for this hardening.
