# Discord quality evaluation: Fable, Opus and Sonnet

December 17, 2026 UTC. Base `c855287` plus the working tree. **Keep Fable 5.2
Low Fast as the default.** It was the fastest and most consistent configuration
on this slice. Sonnet cost the least but more often added unwanted explanations.
No production configuration was changed.

## Matched baseline

Each model answered the same 24 turns three times, including five conversations
using previous replies and report receipts. Live Anthropic Messages calls, internal
evidence mode, local Discord simulation, frozen markets/search/history, no fallback.
The synthetic cases reflect patterns in feedback, not exported Discord messages.

| Configuration | Original checks | Same answers, v39 checks | Median | p90 | Tool calls | Model calls | USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Fable 5.2 Low Fast | 71/72 | 72/72 | 0.92 s | 1.73 s | 60 | 105 | 12.42 |
| Opus 5.5 Medium | 68/72 | 64/72 | 2.43 s | 4.86 s | 59 | 105 | 3.20 |
| Sonnet 5.5 Medium | 65/72 | 68/72 | 2.16 s | 3.97 s | 58 | 105 | 1.58 |

These are mechanical checks, not judgments of every claim. Median is the midpoint
of the middle observations. Turn latency includes the harness but excludes pacing
between turns, real Discord delivery and live data feeds. This was not a randomized
speed experiment: the batches ran sequentially with different efforts and speeds.

- All three handled the chart comparisons where the intraday sign opposed the
  move since the chart, the earlier-chart callback, and the incomplete basket.
- The initial grader rejected legitimate salary/overhead explanations and multiline
  percentage answers, and missed invented locations. The revision also accepts
  equivalent statements about unknown venues and crossing a strict boundary.
  The v39 column regrades unchanged raw answers, not new model calls.
- Opus repeatedly inferred the organizer's home from a hosting offer. It also
  answered "about" the equality point once where a price strictly below it was
  requested. Sonnet added unasked sports-team interpretations and presumed times.
  In the downgrade case, it described two named rating cuts as only one documented
  cut. The keyword checks missed this, so review the actual replies as well.

## Retests

Same v39 scoring on both sides. Seven turns per model, three repeats: the three
scheduling turns, revenue banter, a price threshold, an unknown venue and an inverted
threshold. The two transfer cases were added after the first baseline, before
changing the prompt. They are probes, not an independent test set.

| Configuration | Original prompt | First revision |
| --- | ---: | ---: |
| Fable | 21/21 | 20/21 |
| Opus | 13/21 | 21/21 |
| Sonnet | 17/21 | 18/21 |

The revision preserves the referenced thread, leaves unstated details out, and
distinguishes a strict bound from equality. Opus stopped inventing locations.
Fable gave one 292-character explanation in response to a casual remark. Sonnet
still supplied speculative alternatives. We also reran nine Sonnet research and
history attempts: 8/9 passed. One crossed the 20k token limit after calling the
frozen calculator with unsupported code. It returned correct numbers, but the
fixture does not test arbitrary Python execution.

The final wording restores a one-line default for banter and simple callbacks.
It was checked on **subsets**, not a fresh full sweep:

- Fable 6/6 on revenue and older banter prompts. The long revenue reply did not recur.
- Opus 11/12 on scheduling and revenue. Once it also mentioned an unrelated plan.
- Sonnet 10/12 on the same selection. One unnecessary history lookup and two
  wordy replies; in a separate two-turn smoke test it overexplained the joke but
  gave two useful reasons when asked seriously. Do not interpret these as an
  overall win for every model.

## Artifacts and cost

[Machine-readable comparison and prompt fingerprints](comparison.json) |
[Combined Fable baseline](fable-combined-baseline.json). Each report below has a
separate raw attempt dump including successful turns. The Fable 429 ended the
first batch after 33 scored turns. The other 39 used disjoint case IDs. Pacing
between turns was added after the interruption. No completed prefix was repeated.

| Report | Manifest | Original | v39 | Calls | USD | Traces |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| [fable](fable-results.md) | 37 | 32/33 | 33/33 | 45 | 5.093152 | [Raw](fable-traces.md) |
| [fable-rest](fable-rest-results.md) | 37 | 39/39 | 39/39 | 60 | 7.328000 | [Raw](fable-rest-traces.md) |
| [opus](opus-results.md) | 37 | 68/72 | 64/72 | 105 | 3.195940 | [Raw](opus-traces.md) |
| [sonnet](sonnet-results.md) | 37 | 65/72 | 68/72 | 105 | 1.575570 | [Raw](sonnet-traces.md) |
| [fable-transfer](fable-transfer-results.md) | 38 | 5/6 | 6/6 | 12 | 1.375952 | [Raw](fable-transfer-traces.md) |
| [opus-transfer](opus-transfer-results.md) | 38 | 5/6 | 6/6 | 10 | 0.287648 | [Raw](opus-transfer-traces.md) |
| [sonnet-transfer](sonnet-transfer-results.md) | 38 | 3/6 | 6/6 | 9 | 0.122348 | [Raw](sonnet-transfer-traces.md) |
| [fable-retest](fable-retest-results.md) | 39 | 20/21 | 20/21 | 27 | 2.914592 | [Raw](fable-retest-traces.md) |
| [opus-retest](opus-retest-results.md) | 39 | 21/21 | 21/21 | 28 | 0.796188 | [Raw](opus-retest-traces.md) |
| [sonnet-retest](sonnet-retest-results.md) | 39 | 26/30 | 26/30 | 46 | 0.697378 | [Raw](sonnet-retest-traces.md) |
| [fable-brief](fable-brief-results.md) | 39 | 6/6 | 6/6 | 6 | 0.633136 | [Raw](fable-brief-traces.md) |
| [opus-brief](opus-brief-results.md) | 39 | 11/12 | 11/12 | 12 | 0.338756 | [Raw](opus-brief-traces.md) |
| [sonnet-brief](sonnet-brief-results.md) | 39 | 10/12 | 10/12 | 13 | 0.183512 | [Raw](sonnet-brief-traces.md) |
| [sonnet-depth-smoke](sonnet-depth-smoke-results.md) | 39 | 1/2 | 1/2 | 2 | 0.027272 | [Raw](sonnet-depth-smoke-traces.md) |

338 scored turns, 480 completed calls. The per-step token charges sum to
**$24.569444**; one HTTP 429 retained a conservative **$0.377968** reservation.
The shared ledger counted **$24.947412 of $25**. Holds are not confirmed charges.
Usage is estimated before credits, not invoiced spend. Rates per million input/output
tokens: [Fable Fast](https://platform.claude.com/docs/en/build-with-claude/fast-mode)
$16/$80; [Opus and Sonnet standard](https://platform.claude.com/docs/en/about-claude/pricing)
$4/$20 and $2/$10. The local test ledger does not debit the production counter.
