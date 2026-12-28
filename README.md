# Nycti

Nycti is a Discord assistant for a private server. Ask it to check a watchlist,
compare earnings, look up a source, or pick up a conversation where it left off.

## In Discord

Mention Nycti or reply to it. For example:

> @Nycti how did my watchlist do today?
>
> Show YTD gains for my watchlist.
>
> Why did they move in opposite directions?

Nycti renders prices from market data and keeps the symbols attached to the
delivered report. **Refresh** posts a new public report and compares matching
quotes with the one you clicked. **Performance** and **Drawdown** show private
charts for that basket. Price returns exclude dividends. **My Stocks** privately quotes your own saved
watchlist without a model call. **Why?** looks into the largest moves privately.
**Expand** adds detail to a short answer without making another public post.

Reply directly to anyone's public Nycti stock report with **add these to my
watchlist**. Nycti merges the displayed symbols into your own list, skipping
duplicates. Enable memory first. If the result would exceed 40 symbols, nothing
changes.

- `/depth` selects a quick, grounded, or deeper answer. `/cancel` stops a request.
- `/memory enable:true` opts in. State your usual reply length, humor or technical
  depth to save a private preference. Shared conventions stay in the server.
  Inspect notes with `/memories` and delete one with `/memory forget:<id>`.
- With memory on, ask "add 'I prefer trains' to my profile", "replace trains
  with ferries in my profile" or "remove that from my profile". To remove
  several phrases, list them together: "remove Captain and Navigator from
  my profile". Each must match once or nothing changes. View it privately with
  `/memory profile:true`, replace it with `/memory profile_text:<note>`, or
  clear it with `/memory clear_profile:true`. This does not erase chat history.
- Reply "bad bot" to flag a mistake.
- `/confirm` approves an exact reminder or cross-channel message. An explicit personal
  watchlist edit is a settings change and requires memory opt-in.
- `/show debug:true` shows a run trace. `/logs` summarizes timings, tools and usage.
  See `/help` for the full command list.

## Market extras

- **“MU earnings card”** compares reported USD figures with available estimates,
  quotes the outlook and shows release-day AH when available. Use **Sources** to
  check the documents. No matching release means no card.
- **“My watchlist vs the market YTD”** compares daily price returns with SPY,
  QQQ and SOXX. A +2 pp gap means 2 percentage points ahead. **vs Market**
  privately compares the chart's basket over its period (one trading day on
  a quote chart). Up to 20 tickers. Unmatched dates or currencies get N/A.
- **“Ping me if AMD drops below $120”** includes extended hours. **“Alert me if
  MU moves 5% either way”** uses regular prices vs the previous close.
  After `/confirm`, Nycti checks about every five minutes and pings you once
  in the original channel. Brief moves or delayed quotes may be missed.
  Alerts default to 30 days. `/alerts` lists active watches; `/alerts cancel:3`
  cancels your alert #3 here.
- **“Record my prediction: NVDA hits $250 by March 31”** proposes a no-money
  call. Confirmation locks it. Only full regular sessions after confirmation
  count, through the stated date (Eastern). Nycti checks highs/lows after
  close. `/leaderboard` scores +1 per hit and -1 per miss in this channel.
  Incomplete coverage waits up to seven days, then voids without points.

Watches require a US ticker, not a brokerage connection. Limit: 10 active
per member, 40 per server, at most one year. Polling never calls a language
model. General memory stays opt-in; it can carry a recent project decision
into a follow-up and distinguishes temporary topics and inside jokes from facts.

## Run locally

Use Python 3.11+ and a development Discord bot with Message Content Intent enabled.
Invite it to a test server with application commands, channel access, history,
message and attachment permissions. Do not run a second copy of a production bot.

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
cp .env.example .env
```

In `.env` set `DISCORD_TOKEN`, `DISCORD_GUILD_ID`, `OPENAI_API_KEY` and a supported
`OPENAI_CHAT_MODEL`. Start with `python -m nycti.main`. The example uses a local SQLite
file. `docker compose up --build` uses its own persistent volume at `/data`.
For existing installations, check [storage and recovery](docs/sqlite.md) before
switching. Run one replica. Nycti does not make automatic backups.

## Optional capabilities

[.env.example](.env.example) lists the settings. Enable only what you need:

- `TAVILY_API_KEY` enables search and URL extraction. Yahoo supplies market data;
  `TWELVE_DATA_API_KEY` adds a second feed.
- `PROCEDURAL_MEMORY_ENABLED=true` opts into learning reusable tool methods. Only
  validated methods can guide replies. This is independent of personal memory.
- `OPENAI_EMBEDDING_MODEL` adds semantic retrieval. `OPENAI_VISION_MODEL` configures
  an optional image-summary step. Set `EMOJI_AUTO_IMPORT_LIMIT=0` to disable managed emoji imports.
- Set `ANTHROPIC_CHAT_PROFILE=opus-5-6-medium` for Claude Opus 5.6 at standard speed.
  `ANTHROPIC_SPEND_CAP_USD=80` limits the bot's Claude usage to $80 per rolling 32 days
  or 90% of `ANTHROPIC_CREDIT`, whichever is lower.
  Claude can reuse the static tools and system prompt for five minutes.
  `/logs` shows cache usage and net savings. Model fallback, spending limits and private diagnostics are in
  [operations](docs/maintenance.md). Messages and selected context go to configured providers.

## Development

Discord, smoke tests and benchmarks use the same [agent](src/nycti/agent.py).
The model chooses tools; the application enforces permissions, deadlines and
spending limits. Independent reads can run together. A complete server-rendered
report can finish without another model call.

```sh
python scripts/check_ci.py             # lint, types, compilation, offline tests
python -m nycti_benchmarks.routing     # offline tool exposure checks
python scripts/generate_example_prompt.py  # local, synthetic example_prompt.md
```

See [architecture and adding tools](docs/architecture.md),
[benchmarks and results](benchmarks/README.md) and the [changelog](src/nycti/changelog.md).
Live benchmarks use paid models even with frozen tools.
