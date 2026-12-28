# Offline Discord review, December 27

No provider calls, credentials, production messages or model changes. The
[simulator dump](simulation.json) contains scripted turns, tool exchanges,
memory observations and matches against saved decisions. It is not an Opus 5.6
quality or latency measurement.

All 32 scripted turns, six alert/prediction checks and ten memory checkpoints
passed. The six new profile turns cover an unwanted nickname, an attempted
edit to someone else's note, and the caller's remaining preferences after
two simulated days. All 50 archived replays matched the recorded tool exchanges and the
current grades of their recorded answers: 35/38 in the first run and 12/12 in
the retest. The three expected misses were an unnecessary quote request,
volunteering the requester's own private preference when asked about someone
else, and extra chart details. These are old answers, not new outputs.

## Profile follow-up

The [second offline run](profile-followup.json) adds three synthetic turns
to mock Discord v10. After a profile lookup, the same caller names two parts
of a title to delete without restating "my profile". One tool call removes
both. The test inspects the actual prompt two simulated days later to verify
the middle of the title and a separate preference survived in SQLite.
All 35 scripted turns and 16 other checks passed. The archived replay results
were unchanged. This checks the handler, not live model tool selection. Cost: $0.

## What the earlier checks missed

Reviewed 72 paired turns (24 questions, three repeats), hiding model names and
scores until after reading the replies. One reviewer in a coding session, not
a second paid model or a statistical ranking. Pair numbers use the
[blind review command](../../README.md#blind-comparisons-in-a-coding-session).
Rows below are one-based in the original raw traces.

- **Order vs position.** In 14A, 38B and 62B, [Opus 5.5](../2026-12-17-discord-quality/opus-traces.md)
  rows 4-6 inferred the speaker was not in the stock. One pending limit order
  establishes only that it has not filled. [Sonnet 5.5](../2026-12-17-discord-quality/sonnet-traces.md)
  distinguished what was reported. A separate [Fable Standard](../2026-12-17-fable-speed/standard-traces.md)
  check showed the same overstatement as Opus in rows 4-6.
- **Change vs peak.** In 56B, Sonnet row 39 correctly calculated both declines
  and then said the chart caught the peak. The receipt and new quotes show
  two points, not the high. The test should accept the same math without the claim.
- **Requested detail.** In the [December 17](../2026-12-17-mock-discord/suite-traces.md)
  and [December 18](../2026-12-18-fable-discord/suite-traces.md) mock runs, row 34
  returned the right original prices but included daily moves after a prices-only request.

## Regrading, not regeneration

Keeping the same scoring code and archived attempts, compare the manifests at
`5149b090` with live cases v40 and mock Discord v9. These counts can differ
from the historical reports, which used earlier checks.

| Saved run | Previous passes | Revised passes | Newly flagged rows |
| --- | ---: | ---: | --- |
| Opus 5.5 | 64/72 | 61/72 | 4-6 |
| Sonnet 5.5 | 68/72 | 67/72 | 39 |
| Fable Standard | 72/72 | 69/72 | 4-6 |
| Mock Discord Dec 17 | 36/38 | 35/38 | 34 |
| Mock Discord Dec 18 | 38/38 | 37/38 | 34 |

These are narrow regression checks, not general language understanding.
For a future prompt trial, test one replacement for the existing uncertainty
guidance: "State what the evidence establishes, not what it leaves possible.
Keep the claim scoped to the person, item and time observed." Compare against
the unchanged prompt, holding back another conversation outside markets.
Do not count scripted replies as evidence of prompt improvement.
