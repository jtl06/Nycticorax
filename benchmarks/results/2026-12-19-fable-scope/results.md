# Watchlist scope and reply length, December 19, 2026

**Final: 5/5 turns and 46/46 checks.** Fable 5.2 Low Standard ran two new
mock Discord conversations with frozen sources and isolated SQLite. These are
live model calls, not live prices or Discord posts. This is not the full suite.

| Run | Passed | Top-ten tool calls | Cost | Artifacts |
| --- | ---: | ---: | ---: | --- |
| Narrowed watchlist default | 5/5 | 4 | $0.502344 | [Results](scope-results.md), [raw traces](scope-traces.md), [baseline](scope-baseline.json) |
| Source-first retest | 2/3 | 2 | $0.353328 | [Results](rank-retest-results.md), [raw traces](rank-retest-traces.md), [baseline](rank-retest-baseline.json) |
| Final, requested rows only | 5/5 | 2 | $0.473056 | [Results](scope-retest-results.md), [raw traces](scope-retest-traces.md), [baseline](scope-retest-baseline.json) |

The first run ranked correctly but also guessed 15 tickers in two quote batches.
One batch failed. Reading the dated ranking before quoting candidates eliminated
both batches in the retests. The middle run listed the correct three names but
added out-of-scope companies in a postscript. The final prompt asked for only
the requested rows and basis. The scoring rules stayed the same.

## Final replies

- Both compensation replies stayed short and used no tools.
- The first member received [one overnight chart](chart-b6666c3784045740.png).
- Another member's unqualified top ten used search and extraction of the
  July 9 closing snapshot. All ten values and ranks matched, including two
  companies outside the caller's ten-symbol list.
- The watchlist follow-up kept the close, correctly substituted FENN for PAVO
  in third place, and made no further tool calls.

Mean simulated latency was 2.52 s; the broad ranking took 6.224 s. One sample
per final turn does not establish a speedup. [Usage and trace hashes](accounting.json):
19 calls cost $1.328728 against a single $2 cap, including all retests.
