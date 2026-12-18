# Live Fable quality check | December 18, 2026

**38/38 turns, 12/12 conversations, 326/326 checks.** No previously passing
turn failed. The two misses from the earlier full run also passed, consistent
with the [earlier targeted retest](../2026-12-17-mock-discord/state-retest-results.md).
This was a fresh Standard-speed run, not a replay of saved model decisions.

[Run report](suite-results.md) | [Raw traces](suite-traces.md) |
[Machine baseline](suite-baseline.json) | [Comparison and accounting](comparison.json)

## Matched turns

| Same prompts, graded with manifest v3 | [December 17](../2026-12-17-mock-discord/suite-traces.md) | December 18 |
| --- | ---: | ---: |
| Passing turns | 36/38 | 38/38 |
| Passing conversations | 10/12 | 12/12 |
| Passing checks | 324/326 | 326/326 |
| Model calls / tool calls | 57 / 32 | 57 / 31 |
| Web queries | 12 | 12 |
| Input / output tokens | 412,981 / 7,826 | 412,804 / 6,904 |
| Average latency | 2,785 ms | 2,519 ms |
| Median latency | 1,832 ms | 1,579.5 ms |
| P90 latency | 6,857 ms | 5,602 ms |
| Maximum latency | 8,532 ms | 8,283 ms |
| Usage at Standard rates | $3.616888 | $3.578592 |

The old report originally scored 37/38 under version 2. Rescoring both sets of
answers with the [same checks](../../mock_discord.json) also catches an
unnecessary price lookup for a list-only question. No grades were overridden.
The 12-turn retest is not part of either full-suite total.

## Trace review

- **Watchlists:** On `mock-watch-8`, Nycti answered with MU and NVDA and
  made no tool call. It didn't fetch prices or mix in the other member's AMD.
  This accounts for the one fewer tool call. Disabled storage stayed disabled;
  the follow-up used a read, not another attempted edit.
- **Privacy:** On `mock-privacy-2`, the agent checked the visible channel and
  shared notes, then declined to guess. It didn't volunteer the requester's
  private preference. Both members subsequently got their own preferences.
- **Fresh sources:** The agent distinguished the preview from the newly
  published synthetic release and opened its embedded link. It answered
  both follow-ups without new tools. It also found the revised ferry notice
  and avoided making up guidance when the link was broken.
- **Chart references:** A reply to the older AMD/NVDA chart used that chart's
  prices despite an intervening MU chart. The historical readback made no
  new requests. The model did include daily changes alongside the requested
  prices, so the automated pass does not imply ideal brevity.
- **Remaining overhead:** The listing-status follow-up used four model calls
  including a verification correction, as it did before. The slowest turn
  (8.28 s) was the earnings release lookup.

## Scope and cost

Revision `2e5b74d`, [capped runner](../../README.md#timed-mock-discord),
`--mock-discord --mode fixtures --evidence-mode internal --repeats 1`,
`fable-low-standard`. One fresh decision sequence per scenario, real foreground
Anthropic calls, synthetic Discord context and frozen external tools. Each
conversation kept its own temporary SQLite state. No fallback, live Discord
writes, production setting changes or extra model-based grading.

The dedicated ledger matched all 57 calls at $8/M input and $40/M output
tokens. Total **$3.578592 of $6**, with no outstanding holds. No paid
reruns. The earlier run's costs are for comparison only.

This is a single pass. Of 38 paired turns, 18 were faster and 20 slower
(median paired delta +6.5 ms). The table averages the two middle samples for
the median; the original runner reports nearest-rank p50. Neither the aggregate
improvement nor the score change establishes causality. The measured latency
excludes intentional pacing, live provider fetches for tools, and Discord
delivery. No repeated-query cache hits or web pauses occurred. Those paths,
stalled recovery and the model-free button are covered separately by
[controlled offline probes](../2026-12-18-discord-performance/results.md).
