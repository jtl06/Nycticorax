# Timed mock Discord | December 17, 2026

**Fable 5.2 Low, Standard speed.** Nycti could find a preview but not the new
release when a search excerpt cut through its URL. With the link intact it
read the release in all three repeats and answered all three guidance follow-ups
without another tool call. This reproduces a failure mode, not proof that every
missing live release is a local formatting problem.

## Recorded runs

| Run | Original pass | Same checks (v3) | Model calls | Tool calls | Median ms | Usage USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Interrupted](before-results.md) / [raw](before-traces.md) | 3/3* | 3/3* | 6 | 6 | 4,284 | 0.398368 |
| [Clipped link](baseline-results.md) / [raw](baseline-traces.md) | 3/12 | 3/12 | 36 | 34 | 9,247.5 | 2.579296 |
| [Preserved link](retest-results.md) / [raw](retest-traces.md) | 6/12 | 12/12 | 27 | 24 | 5,085.5 | 1.868512 |
| [All 12 scenarios](suite-results.md) / [raw](suite-traces.md) | 37/38 | 36/38 | 57 | 32 | 1,832 | 3.616888 |
| [Two state scenarios](state-retest-results.md) / [raw](state-retest-traces.md) | 12/12 | 12/12 | 13 | 8 | 1,328 | 0.793144 |

[*Comparison data, trace hashes, exceptions and spend*](comparison.json).
Original baselines: [clipped](baseline-baseline.json), [preserved](retest-baseline.json),
[full](suite-baseline.json), [state](state-retest-baseline.json).
Medians here average the middle two observations for even sample counts;
the runner's displayed p50 uses nearest rank. Sequential runs with small
samples measure behavior, not a production speedup.

\* The first batch recorded three pre-publication turns, not complete
conversations. A later request hit HTTP 400 after an evidence update changed
the prefix associated with signed thinking blocks. A separate diagnostic
attempt also stopped before a complete turn. The capped runner stops on
provider failure, not just budget exhaustion. Neither unfinished turn has
a complete trace. The comparison runs both use the signature fix: keep the
blocks on an unchanged prefix and discard invalidated thinking only, preserving
the actual tool calls and results. See [Claude troubleshooting](https://platform.claude.com/docs/en/build-with-claude/thinking-troubleshooting).

## What changed

- **Fresh releases.** Four probes, three repeats each. Both builds distinguished
  estimates from results before publication (3/3). After minute 10 a synthetic
  archive linked to a new document. The old 180-character excerpt split that
  URL. Preserving the complete link within a bounded allowance changed release
  retrieval, next-quarter guidance and a separate ferry-notice task from 0/3
  to 3/3 each. Guidance follow-ups used seven tools before and zero after.
  Separate controls kept guidance withheld or supplied an already broken link;
  the model should not invent the missing information.
- **Checks.** The v1 grader missed six correct answers with a B suffix on
  billions. V2 accepts equivalent billion units or the correct range, not
  millions. V3 also rejects quote calls for list-only requests. Scores in the
  v3 column re-evaluate the original answers and tool evidence, not new samples.
- **Full run.** Ten of twelve complete conversations passed v3. On the eighth
  watchlist turn Nycti gave prices when asked for the list. On a question about
  another member it unnecessarily mentioned the requester's own preference;
  it did not read the other member's private row. After narrowing the quote hint
  and clarifying private context, both conversations passed from the start.
  Only those two were rerun. No claim of a second 38/38 run.

## Reproduction and accounting

The [synthetic manifest](../../mock_discord.json) uses a simulated July 10 clock,
frozen providers, actual earlier replies, and disposable SQLite per conversation
and repeat. The fictional issuer has no quote feed. Prices, chatter, company
reports, dates and member records are test data. No Discord writes, live market
feeds, background models, fallback providers or production setting changes.
Captured on `45ca820` plus local changes, before the later ticker-order update.

Use the [capped runner](../../README.md#timed-mock-discord) only with a new
authorization. The paired case selection was `--case-id mock-earnings-3
--case-id mock-transfer-1 --repeats 3`. The full suite ran once without filters.
State retest: `--case-id mock-watch-8 --case-id mock-privacy-4 --repeats 1`.
To check a saved batch offline from the repository root:

```sh
python -m nycti_benchmarks.review benchmarks/results/2026-12-17-mock-discord/retest-traces.md --rescore-with benchmarks/mock_discord.json
```

At the runner's [Standard rate](https://platform.claude.com/docs/en/about-claude/pricing)
of $8 input / $40 output per million tokens, the 77 recorded turns used
139 model calls ($9.256208). Four completed calls during interrupted attempts
add $0.283936, or **$9.540144 estimated usage**. Two unconfirmed reservations
add $0.527072 for **$10.067216 accounted against a $15 local ceiling**.
Reservations are conservative bounds, not confirmed charges. The private spend
ledger is separate from production and is not included here.
