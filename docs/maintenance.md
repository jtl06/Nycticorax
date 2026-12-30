# Operating Nycti

## Providers and limits

See [.env.example](../.env.example) for the complete settings. Use a development
bot for local work. Never share tokens, database files or incident bundles.

- `OPENAI_CHAT_MODEL` is the default. `OPENAI_QUICK_MODEL` and `OPENAI_DEEP_MODEL`
  override individual profiles. `OPENAI_CHAT_MODEL_FALLBACKS` stays on the primary
  endpoint. Set all three `OPENAI_FALLBACK_*` values for a separate chat provider.
- `OPENAI_DAILY_TOKEN_BUDGETS` takes comma-separated `model=limit` entries.
  Configure `OPENAI_DAILY_TOKEN_FALLBACK_MODEL` when using it. Local limits do not
  establish eligibility for provider credits.
- Leave `ANTHROPIC_CHAT_PROFILE` blank to disable Claude chat. `opus-5-6-medium` uses
  `claude-opus-5-6` at medium effort and standard speed. This profile and the
  alternatives `opus-medium` (Opus 5.5), `sonnet-medium`, `fable-low-standard` and `fable-low-fast`
  route eligible foreground text, selected context and tool results to Anthropic.
- `ANTHROPIC_MEMORY_PROFILE=sonnet-5-6-medium` sends opted-in memory extraction
  and consolidation to `claude-sonnet-5-6` at medium effort and standard speed.
  On provider rejection or budget exhaustion the configured OpenAI memory route
  can run within the same eight-second deadline. Clear the profile to return to
  that route. Other background tasks and embeddings are independent.
- Set `ANTHROPIC_API_KEY` and `ANTHROPIC_CREDIT` in whole dollars. All profiles
  share a rolling 32-day limit of 90% of that credit. To lower that limit, set
  `ANTHROPIC_SPEND_CAP_USD` in whole dollars (e.g. 80; blank keeps 90%, zero
  sends every call to the fallback). Changing profiles or lowering the cap
  preserves previous spend. Inconclusive calls retain their reservations.
  This guard excludes separate benchmark ledgers, other apps and fallback
  provider charges. Set a workspace limit too.
- `DISCORD_INVOCATION_MODES` defaults to `mention_reply`. Add `,explicit_name` for
  messages starting with `DISCORD_INVOCATION_NAME`. Remove any retired modes before startup.

## Claude caching

Nycti sets one explicit five-minute breakpoint at the end of the packaged
system prompt, after the ordered tool definitions. Dynamic instructions, time,
Discord messages, memory and tool evidence come later. Exact tool continuations
can reuse already prepared messages locally within one reply. There are no
warm-up requests. Changing the tools, prompt, model or speed can cause a miss.

The guard reserves for a cold write plus maximum output. It settles fresh,
written and read inputs at their separate [Claude rates](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
including the [speed multiplier](https://platform.claude.com/docs/en/build-with-claude/fast-mode).
Prompt totals include all three buckets once. Costs round up once per call to
the nearest microdollar. The rolling guard does not reset on a billing date.

In `/logs`, hits count metered Claude calls with any read. Read and write
counts are tokens. Net saved compares with the same uncached input, including
write premiums, so it can be negative. Times are average model-turn milliseconds
with and without a hit, not a controlled latency comparison. Older records
without cache accounting are excluded. `/show debug:true` gives per-reply totals.

## Investigate a reply

Start with `/logs` for aggregate timing and `/show debug:true` for an individual
trace. Set `ERROR_DEBUG_CHANNEL_ID` only to a restricted channel. Explicit feedback
creates a redacted archive. `PERSIST_BAD_BOT_DIAGNOSTICS=true` also keeps expiring
response snapshots across restarts; these can contain sensitive conversation context.

```sh
railway deployment list --service Nycticorax --limit 2 --json
railway logs --service Nycticorax --since 24h --lines 100 --filter '@level:error OR @level:warn'
```

Railway's volume is not mounted by a local `railway run`. For a local audit use a
[manual SQLite copy](sqlite.md), note the snapshot time, and work from the repo root:

```sh
python scripts/profile_latency.py --database "$SNAPSHOT_PATH" --days 7
python scripts/collect_maintenance_snapshot.py --database "$SNAPSHOT_PATH" --guild-id "$GUILD_ID" --hours 24
python scripts/read_bad_bot_feedback.py --database "$SNAPSHOT_PATH" --limit 5
```

These commands are read-only. The first reports timings and feature counts across
the database. The second writes a guild-scoped report under `.local/maintenance/`
(mode 0600). The third prints recent feedback across the database. `--clear` deletes
only the displayed rows and requires explicit approval. Keep feedback and full traces
private. Agent-run latency excludes some
Discord work. Check scope and freshness before treating unused memory as stale.

## Live resource checks

On a deployment with profiling enabled and authorized SSH access:

```sh
railway ssh --service Nycticorax --environment production -- python -m nycti.resource_profile --pid 1
railway logs --service Nycticorax --since 5m --lines 20 --filter resource_profile
```

The CLI checks the process and handlers before signaling it. Do not send raw
signals. `RESOURCE_PROFILE_INTERVAL_SECONDS` controls periodic samples (0 disables).
For a short allocation comparison, add `--trace start`, exercise one request, then
use `--trace snapshot` and `--trace stop`. Check `allocation_trace` logs. This can
pause the event loop, stops automatically after ten minutes, and only sees Python
allocations made after start. Compare similarly warmed idle samples separately
from tracing overhead, process peaks and container file cache.

## Reproduce

Turn a verified failure into a short synthetic [replay](../benchmarks/README.md).
Use `python -m nycti.smoke --help` for direct, isolated requests. Smoke runs and
live benchmarks can spend API credit. [Maintenance policy](maintenance-policy.json)
defaults to offline tests only. No scheduled maintenance agent runs.
