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
- Reply "bad bot" to flag a mistake.
- `/confirm` approves an exact reminder or cross-channel message. An explicit personal
  watchlist edit is a settings change and requires memory opt-in.
- `/show debug:true` shows a run trace. `/logs` summarizes timings, tools and usage.
  See `/help` for the full command list.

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
- Optional `ANTHROPIC_CHAT_PROFILE` choices are `fable-low-fast`, `fable-low-standard`, `opus-medium`
  and `sonnet-medium`. Model fallback, spending limits and private diagnostics are in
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
