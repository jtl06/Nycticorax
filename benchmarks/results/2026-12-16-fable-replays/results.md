# Nycti conversation and watchlist replays

December 16, 2026 Pacific. Manifest 36, working tree based on `9a701f9`.
Fable 5.2 Low Fast, synthetic conversations and frozen tools. No Discord posts,
live market feeds or real user memory. The smoke used cited evidence; subsequent
batches used normal Discord-style internal evidence. Timings include the live
model but not real Discord/network tool latency.

| Batch | Passed | Model calls | USD | Raw attempts |
| --- | ---: | ---: | ---: | --- |
| [History smoke](history-smoke-results.md) | 1/1 | 2 | 0.229408 | [JSON](history-smoke-traces.md) |
| [First replay](conversation-results.md) | 24/27 | 35 | 4.025488 | [JSON](conversation-traces.md) |
| [Word-count hint](walkthrough-results.md) | 0/3 | 3 | 0.432704 | [JSON](walkthrough-traces.md) |
| [Compact steps](walkthrough-compact-results.md) | 3/3 | 3 | 0.347440 | [JSON](walkthrough-compact-traces.md) |
| [Chart and conversation rerun](final-replay-results.md) | 24/27 | 33 | 3.765888 | [JSON](final-replay-traces.md) |
| [Final style retest](style-final-results.md) | 6/6 | 6 | 0.667024 | [JSON](style-final-traces.md) |

**What changed**

- The history cases passed 6/6 on both broad runs. A single targeted read recovered
  the speaker's choice over a newer guess, or admitted when the sample lacked evidence.
- The first replay included chart fallback text in history. The rerun rendered real
  images, carried only the attachment marker and public receipt, and removed the duplicate
  reply target. All nine multi-turn checks and three existing watchlist checks passed.
  The second member read the largest gain without a new call, then refreshed the other
  two symbols without switching to their own basket. Public and private Discord button
  behavior was tested offline separately.
- The casual reaction and serious follow-up passed 6/6 in each broad run. A technical
  walkthrough initially had a median 2,037 characters. A word-count hint still failed
  all three times. Compact steps helped, but lengthened simple definitions in the rerun.
  Distinguishing those tasks gave medians of 160 characters for definitions and 555 for
  walkthroughs, with all required concepts present. Checks and length limits stayed fixed.
- An offline rescore of all 67 attempts added an explicit ban on deep research to
  the nine new cases. All statuses were unchanged. Raw reports keep their original
  checks. The history tool description and excerpt clipping were refined after the run.
- The last six retries cover both style prompts only. The other cases were not rerun
  after that wording change. This is an iterative diagnosis, not a full-suite pass,
  a blind holdout or a controlled latency comparison. The memory examples inject a
  synthetic snapshot; opt-in, extraction, authorship and corrections are tested offline.

**Accounting:** 67 scored attempts, 82 Messages calls. Usage-based estimate $9.467952
of $10, reconciled against the isolated ledger. No fallback or credits assumed.
[Fast mode pricing](https://platform.claude.com/docs/en/build-with-claude/fast-mode)
at the time of the run: $16 per million input tokens and $80 per million output tokens.
