# YTD watchlist chart: Fable Standard, December 19, 2026

**3/3 passes, 36/36 checks.** Three fresh mock Discord sessions received the
same unhinted request: "YTD gains for watchlist". This was one targeted case
(`mock-ytd-1`, manifest v4), not a rerun of the full suite.

| Attempt | Checks | End to end | Model calls | Tool calls | Attachments |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 12/12 | 1,879 ms | 1 | 1 | 1 |
| 2 | 12/12 | 1,838 ms | 1 | 1 | 1 |
| 3 | 12/12 | 1,798 ms | 1 | 1 | 1 |

Fable 5.2 Low Standard chose `market_report` with `view=performance`,
`period=ytd`, `display=image` and `finish=true` every time. It used the saved
watchlist rather than supplying symbols. Each reply contained one identical PNG,
no caption, no duplicate text report and no second model turn. All 13 tickers
were present: 12 signed price returns and one N/A for missing history.

The model calls were live. The watchlist and market data were synthetic, and
Discord delivery was simulated. Mean latency was 1.838 s; this excludes live
market and Discord network latency. The run ledger recorded **$0.188448** of
the $1 cap for 21,156 input and 480 output tokens.

[Runner results](ytd-results.md) | [Raw traces](ytd-traces.md) |
[Baseline](ytd-baseline.json) | [Usage and artifact hashes](accounting.json)

![Nycti's YTD chart with synthetic prices](chart-12b1e0c642bbeeee.png)
