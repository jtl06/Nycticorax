# Market search comparison | 2026-12-31 UTC

**Recommendation: try Exa Auto first for earnings and current market news.**
Keep direct price feeds for quotes. Keep Tavily for search fallback, extraction,
images and existing page monitors. Do not force live fetching on every search.
This was a retrieval experiment, not a deployment or a test of final Discord answers.

## Paired results

All 108 calls returned HTTP 200 and five results. A hit means at least one
qualifying source in the first three results, not necessarily a complete answer.
Each column uses the same questions and the same evidence rules across providers.

| Search | Earnings: issuer or SEC /18 | News: dated match /18 | First-ranked hits /36 | Median | Mean | Slowest |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Exa Auto | 18 | 17 | 32 | 417.5 ms | 465.4 ms | 803 ms |
| Tavily Basic | 6 | 5 | 8 | 646.5 ms | 673.8 ms | 936 ms |
| Basic + `max_age_hours=0` | 4 | 5 | 7 | 599.5 ms | 672.1 ms | 3,306 ms |

Exa was faster than Basic on 30/36 pairs (median paired saving 231.5 ms)
and than forced-live on 27/36 (170 ms). The two Tavily modes returned
identical ordered top-three URLs on 32/36 queries. Fetching a selected page
live does not make it the right article. Even inspecting all five results
did not add qualifying sources in this sample.

- On "MU guidance next quarter", both Tavily variants led with a fiscal
  2023 report. Exa led with the [current issuer release](https://investors.micron.com/news/press-release/2026/Micron-Technology-Inc--Reports-Record-Results-for-the-First-Quarter-of-Fiscal-2027/default.aspx).
- Exa's miss: the undated Monday question found a December 7 selloff instead
  of December 28. Both Tavily modes found a plausible but undated CXMT
  story at rank 3. Counting that would change their news counts to 6/18.
  Explicitly naming the date worked for all three.
- For each of 12 scenarios, variant 1 was short, 2 conversational and 3
  date/period specific. Hits by variant were 12/11/12 for Exa, 1/0/10 for
  Basic, 0/0/9 for forced-live. The longer versions also differ in wording.
  These are correlated observations, not 36 independent market events.

## How much gets through to Nycti?

[Nycti's web tool](../../../src/nycti/chat/tools/content.py) requested five
results and showed three [short snippets](../../../src/nycti/tavily/formatting.py) at the tested revision.
Replaying the same responses offline gives these counts of earnings queries
with **both reference figures** in the titles and text across results:

| Search | Original ~180 chars, top 3 | 600 chars, top 3 | Full returned text, top 3 | Full returned text, top 5 |
| --- | ---: | ---: | ---: | ---: |
| Exa Auto | 8/18 | 18/18 | 18/18 | 18/18 |
| Tavily Basic | 2/18 | 10/18 | 10/18 | 12/18 |
| Basic + live | 2/18 | 10/18 | 11/18 | 13/18 |

This is a literal number-availability diagnostic, not a score for accounting
basis, correctness of the model's answer, or whether the numbers came from
the same page. It can miss equivalent figures expressed in different units.
Exa highlights were joined in order before applying the same text budget.
The 600-character comparison was exploratory. A network-blocked replay
through the updated web tool preserved the first three source URLs in all
108 responses and reproduced the 600-character counts above. Results here
cannot establish how many follow-up calls longer excerpts will save.

## Method and limits

- Base `b03f60b`. Local host, Dec 30, 2026, 23:49-23:50 Eastern.
  [36 fixed queries and references](cases.json) in 12 groups, three distinct
  phrasings each. No scores or reference figures were sent. All arms ran
  sequentially with the same HTTP client settings, fresh connections, no
  retries and a rotated order. Each arm went first 12 times. First trio was
  checked for cost and format and counted once. Timings include transport,
  not model generation, tools after search, or Discord.
- [Requests](run.py): Exa `type=auto` with [highlights](https://exa.ai/docs/search/highlights),
  Tavily Basic with and without [live fetching](https://docs.tavily.com/documentation/api-reference/endpoint/search).
  No topic, site, country, date or time filters. This does **not** compare
  tuned Tavily news/finance settings or simulate release-minute indexing.
  Exa's resolved type field was blank; Auto is the requested mode.
- [Manual review](review.csv) records the first qualifying rank, 0 for no
  verified hit in five. Reviewed returned titles, URLs, dates and result text;
  did not open every link. Earnings require the correct issuer or SEC report
  for that period, not a syndication, preview or generic tracker. News needs
  the specified event and session, with date evidence in the result. Adjacent
  days, unsupported intraday quotes and forecasts do not count. The date can
  come from provider metadata; the default Tavily responses here lacked it.
  One review, not independent double grading.
- No live LLM, Discord content or production database. [Per-request metrics](results.json)
  include a digest of the raw traces. The complete provider JSON and reservation
  ledger stay private under `.local/maintenance/2026-12-31-search/` at the
  repository root. Headers and keys are not included. From this checkout,
  `PYTHONPATH=src python benchmarks/results/2026-12-31-search/score.py`
  [recomputes](score.py) the metrics from those files without network access.
  The ranks only apply to this capture.

## Free credits

36 Auto calls at $0.007 = $0.252 of [Exa Starter credit](https://exa.ai/pricing).
72 one-credit [Tavily searches](https://docs.tavily.com/documentation/api-credits)
against 736 free credits available before the run. Both totals match the individual
API response meters and the pre-request ledger. Tavily's account-level counter
had not moved at the initial recheck; allow for all 72 credits regardless.
Expected out-of-pocket cost $0 on the confirmed free plans; not a billing invoice.
The pilot and all other calls count toward the same authorization. No allowance
remains for new requests under it.
