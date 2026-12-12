# Fable Low Fast vs Sol Medium

December 11, 2026 Pacific. Base c6a8294 with local Claude integration and Sol
Responses routing. Manifest 32. Live model calls, temporary SQLite, synthetic
Discord messages, frozen market data. No Discord delivery or live quote latency.

| Case | Fable median ms | Sol median ms | Passed per model |
| --- | ---: | ---: | ---: |
| Suggested comeback | 950 | 2001 | 3/3 |
| Actual quote | 848 | 2337 | 3/3 |
| Active watchlist | 943 | 2084 | 3/3 |
| All attempts | 896 | 2084 | 9/9 |

Mean latency: Fable 934 ms, Sol 2214 ms. Fable was quicker in all nine
matched pairs. Both used one market_report on each watchlist run and no
tools for the two conversational prompts. Both understood the attribution
distinction; Sol's comeback replies were shorter. No claim about longer
research, real provider latency or tool-result synthesis from this sample.

Fable used Messages with low effort and verified fast speed. Sol used
Responses with medium effort. Standard Sol Chat Completions returned 400
before the first scored Sol batch: function tools with reasoning effort were
unsupported. Switched the adapter and resumed without rerunning Fable's first
batch. Completed batch order: F/S, S/F, F/S. No model fallback. The planned
additional multi-turn comparison was not started due to the spending guard.

Accounting ceiling: $1.508172 of $2, including Fable $1.206112, successful
Sol calls at most $0.180505 and the rejected request's full $0.121555
reservation. Not an invoice. Ledger units are microdollars. The guard
reserved serialized bytes plus 2048 input tokens and full allowed output
before each request. Rates per million input/output: Fable Fast $16/$80,
Sol $5/$10 (conservatively allowing for cache writes). No credits assumed.

The dated folder holds one results report, raw attempt dump and JSON
baseline per batch, plus spend.json. The latest traces concatenate the
six unchanged runner dumps in completed order.
