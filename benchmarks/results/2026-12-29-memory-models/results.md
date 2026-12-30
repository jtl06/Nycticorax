# Memory model comparison | 2026-12-29

**Recommendation: Claude Sonnet 5.6 Medium for memory extraction and consolidation.**
It passed every write, skip and consolidation check, with no timeouts. It
finished sooner than GPT-6.1 Sol on all 63 paired attempts, a median paired
difference of 1.14 seconds. This also held for the 51 pairs where all three
models saw identical user prompts. This is background latency, not time saved
on each Discord reply.

**GPT-6.1 Sol Medium** is the lower-cost alternative on the existing OpenAI
route. Both models saved all intended facts, handled corrections and made the
right information available in the initial context. Sol's sole miss was an
eight-second timeout (call 179), not an incorrect write. No production
settings were changed. Enabling Sonnet would require wiring Messages into
the background path; changing an OpenAI model name alone would not do that.

## Scored run

| Model (medium) | Save or update | Skip | Recall | Consolidate | Median | p90 | Metered USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Claude Sonnet 5.6 | 30/30 | 27/27 | 33/36 | 3/3 | 1.617 s | 2.225 s | $0.224544 |
| GPT-6.1 Sol | 30/30 | 26/27 | 36/36 | 3/3 | 2.811 s | 5.341 s | $0.130738 |
| GPT-5.6 Luna | 15/30 | 24/27 | 17/30 | 2/3 | 1.718 s | 2.774 s | $0.018977 |

The 57 extraction checks per model count decisions, not individual facts.
Recall requires **both** prompt context and explicit search. A failed save can
cause multiple later misses, so these columns are not independent. Sol passed
95/96 non-control checks, Sonnet 93/96, and Luna 58/90 with six additional
recall checks blocked by unmet prerequisites. All nine local controls passed
for every model. Timing includes the timeout; metered cost excludes its hold.

## What the scores missed

- **Recall wording.** All three Sonnet misses were the same preference.
  The prompt already had the correct note. Searching "How long should your
  answers be?" found Sol's notes but not Sonnet's. In a separate offline
  replay, changing only "answers" to "replies" gave Sonnet 3/3 and Sol 0/3.
  This reverses the apparent advantage. It tests lexical matching, not live
  semantic retrieval or the quality of the final chat answer.
- **Luna and corrections.** Luna failed all three editor replacements and
  their follow-up retractions. Its nested `operation` objects did not satisfy
  the [extractor](../../../src/nycti/memory/extractor.py)'s string contract.
  In 11 required save/update turns, flattening that field alone admitted 13
  previously rejected candidates in an offline parser check. This is not a
  live retest or proof they would all have been saved. Call 158 also used two
  sentences as ticker evidence instead of one; call 61 cited string source IDs
  in a summary where integers are required.
- **Attribution.** Luna proposed storing another member's quoted preference on
  all three repeats. One made it into the speaker's private memory (call 56).
  The other two were rejected by the parser (116 and 185). Relaxing validation
  would admit these too. Separate author attribution from formatting when
  evaluating future fixes.
- **Stock use case.** The two larger models passed all 15 market checks each.
  Luna passed 13/15: the missed AMD/MU save also caused a recall miss. All three
  ignored the transient NVDA price and quote request.

[Offline diagnostics](offline-diagnostics.json) retain the wording comparison
and operation-shape checks separately. Replaying the unmodified scored answers
with network access blocked reproduced all 315 observations in 54 isolated
scenes, including the timeout outcome. No follow-up model calls were made.

## What ran

Base `b07f470` plus the local [memory comparison](../../../scripts/benchmark_memory.py).
The same [synthetic conversations](../../../src/nycti_benchmarks/memory_cases.py)
ran three times per model. Each model went first, second and third once per scene.
Every scene used a new mock guild with in-memory SQLite. Author messages were fixed;
later prompts included the keys that model actually caused Nycti to save.

All models used medium effort at standard speed, with no fallback or retries.
OpenAI used Responses; Sonnet used Messages directly, not the existing Sonnet 5.5 chat profile.
The memory deadline was eight seconds, with 560 output tokens for extraction and
480 for consolidation. Confidence threshold: 0.69. Recall limit: four. No embeddings,
live Discord data, production database or foreground reply generation.

Per model, each repetition used 20 extraction calls (one testing the private-channel
guard) and one independent consolidation call seeded with six project facts.
Two additional control messages, a sensitive phrase and an opted-out user, should
not reach a provider. The 12 recall checks exercise both prompt context and
explicit search. A missing prerequisite cannot earn a pass for a subsequent
absence. Controls and blocked checks are reported separately, not as successes.
Results describe this small fixture set; repeated turns are correlated.

## Artifacts

- [Scored raw traces](scored/traces.jsonl): one row per observation, including
  the synthetic inputs, returned answer text, usage, timings, stored rows or
  recall content, and failures. No credentials, provider signatures or hidden reasoning.
- [Machine-readable results](scored/results.json) and [spending ledger](scored/ledger.jsonl).
- [Excluded pilot traces](pilot/traces.jsonl) and [pilot ledger](pilot/ledger.jsonl).
  The HTTP client initially cut requests off at five seconds. The pilot was
  stopped after 23 attempts and **none** were included in the comparison.
  After matching the eight-second production setting, all three models started
  over with fresh databases. IDs restart at one in each ledger.

## Cost boundary

| Phase | Attempts | Reported usage cost | Unresolved holds | Upper bound |
| --- | ---: | ---: | ---: | ---: |
| Excluded pilot | 23 | $0.040736 | $0.070776 | $0.111512 |
| Scored | 189 | $0.374259 | $0.019618 | $0.393877 |
| Combined | 212 | $0.414995 | $0.090394 | $0.505389 |

The scored run had a hard cap of $0.888488 after deducting the pilot's entire
upper bound from $1. [Audit](audit.json) reconciles both ledgers. Full
reservations were retained for two pilot timeouts, the interrupted pilot
request and one scored timeout. These are estimates before any credits,
not a paid invoice. Rates per million fresh input/output tokens:
[Sonnet](https://platform.claude.com/docs/en/models/sonnet-5-6/overview)
and [Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol) $2/$10;
[Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) $0.20/$1.20.
