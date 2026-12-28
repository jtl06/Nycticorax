# Profile follow-ups, December 28

The [offline simulator dump](simulation.json) adds three synthetic turns to
mock Discord v11. A member asks about shortening a title, another member
suggests a different name, and the original caller agrees to the shorter
title after 16 simulated minutes. One profile write kept the existing handle.
The test checked the stored title and unrelated preference through a new
prompt two simulated days later. Diagnostics dispatch is tested separately.

All 38 scripted turns and 16 alert, prediction and memory checks passed.
All 50 archived replays matched the previous tool results and expected
grades (35/38 and 12/12). This tests execution and persistence, not live model
judgment. No production data or paid API calls.

## Model-directed clarifications (v12)

The [new offline replay](clarifications.json) passed all 41 scripted turns
and 16 state checks. In `mock-clarify`, the caller paraphrased a title after
a clarification. One edit removed the title and preserved an unrelated
preference. The last read used a fresh prompt two simulated days later.

All 50 archived turns retained their grades (35/38 and 12/12). On
`mock-source-2` the issuer notice already answered the question. The old
quote check forced a web search and two more model turns. The replay now
uses the original recorded draft, checks the preceding tool output, and
records the retired steps and old answer in `retired_quote_repair`. It
does not claim a live speedup. No network access or API spend.

## Steering, Undo, personal methods and page alerts

The [offline dump](controls.json) passed 67 scripted checks, including ten
new checks with synthetic members and temporary SQLite. A correction
superseded a pending watchlist write. Only the original member could undo
the edit or load a confirmed method. An unchanged page required no model
review; newly published text triggered one notification.

All 11 controlled-delay and outage probes passed (one sample each). All
50 archived decisions retained their tool results and grades (35/38 and
12/12). The same three original misses remain: an unnecessary report
(`mock-watch-8`), volunteering the caller's unrelated preference
(`mock-privacy-2`), and including unwanted percentages (`mock-charts-4`).
No live providers, Discord messages, or API spend. This checks application
behavior, not how often a live model will choose the new tools.
