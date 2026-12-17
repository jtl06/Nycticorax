# Fable 5.2 Low: Standard vs Fast

December 17, 2026 UTC. **Keep Fast for Discord.** Standard saved $6.19 (49.85%)
on 72 turns, but took longer on every matched turn. The clearest trade-off was
waiting for an answer after tool use: 3.18s median on Standard vs 1.55s on Fast.
No production settings changed.

| Measure | Fast (saved) | Standard (new) |
| --- | ---: | ---: |
| Turns passing, same v39 checks | 72/72 | 72/72 |
| Complete conversations passing | 15/15 | 15/15 |
| Median | 0.915s | 1.784s |
| Mean | 1.080s | 2.275s |
| p90 | 1.729s | 3.924s |
| Slowest | 2.999s | 7.675s |
| Model calls / tool calls | 105 / 60 | 105 / 60 |
| Input / output tokens | 717,062 / 11,852 | 717,669 / 12,188 |
| Cost before credits | $12.421152 | $6.228872 |

## Where the time went

These groups use the Fast tool path, fixed before comparing speed. Each pair
used the same tools in the same order. Of the 45 turns using tools, 35 also
matched on all arguments. Parentheses show the 90th percentile.

| Task | Turns | Fast median (p90) | Standard median (p90) |
| --- | ---: | ---: | ---: |
| Reply without tools | 27 | 0.53s (0.63s) | 0.94s (1.32s) |
| Direct market report | 12 | 0.84s (0.95s) | 1.74s (1.85s) |
| Tool call and follow-up | 33 | 1.55s (2.14s) | 3.18s (5.57s) |

The median paired delay was 921ms. Fast won all 24 case medians. Across all
72 turns, 86.007s of the 86.047s difference was in recorded model time.
The slowest Standard answer was the intraday highs question (trace row 56):
7.663s of 7.675s was model time, with 731 output tokens across two calls.
It included a day-by-day breakdown in addition to the two requested highs.

Both sets passed 912/912 automatic checks. Reading the replies, I found no clear
quality advantage. Standard kept a pending order distinct from a fill, carried
the corrected game time forward, and compared prices with the chart even when
the daily change had the opposite sign. It also preserved the strict price bound
and the unavailable quote. A pass does not certify every incidental claim.

## Comparison design

- Live Anthropic Messages, `claude-fable-5-2`, low effort, internal evidence,
  synthetic Discord history, frozen tools, no fallback. Same 24 turns repeated
  three times, including five conversations per repeat. No real Discord delivery,
  live quote or search wait. Per-turn latency excludes rate-limit pacing.
- Fast came from the earlier [two archived batches](../2026-12-17-discord-quality/results.md).
  Its original v37 score was 71/72. Rescoring the saved answers with v39 accepted
  the legitimate revenue/overhead reply. No Fast calls were paid for again.
- Standard used an isolated export of `a0358c8` with `src/nycti/prompt.md` from
  `c855287`, verified against every Fast trace. The only other runtime changes
  were allowing a temporary `fable-low-standard` profile in settings and pinning
  it in the Claude route and benchmark price list to low, standard, $8/$40 per
  million input/output tokens. Standard omitted the Fast speed flag.
- All 51 standalone or first-turn model inputs matched exactly, as did the tool
  schemas on all 72 turns. Each mode used its own earlier replies for the other
  21 turns. The runs were sequential, not interleaved; provider load and wording
  can affect timing. These results describe this replay, not live Discord p90.
- The comparison uses the midpoint median and nearest-rank p90. The CLI uses
  nearest rank for both (913ms vs 1,782ms p50). Standard exceeded both latency
  limits in the repository comparator, with no failed quality checks.
- Only Standard was charged to this run's $10 cap. All 105 charges reconcile
  to the token counts, with no unresolved reservations. Costs use
  [Anthropic list prices](https://platform.claude.com/docs/en/about-claude/pricing)
  before credits, not invoiced totals.

## Files

- [Paired timings, scores, costs, prompt hash and trace row numbers](comparison.json)
- Standard: [report](standard-results.md), [raw traces](standard-traces.md), [baseline](standard-baseline.json)
- Fast: [raw turns 1-33](../2026-12-17-discord-quality/fable-traces.md), [raw turns 34-72](../2026-12-17-discord-quality/fable-rest-traces.md), [original baseline](../2026-12-17-discord-quality/fable-combined-baseline.json)
