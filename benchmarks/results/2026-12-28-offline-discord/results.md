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
