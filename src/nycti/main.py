from __future__ import annotations

import asyncio
import logging

from nycti.config import Settings
from nycti.db.session import Database
from nycti.io_workers import configure_io_workers
from nycti.resource_profile import resource_profile_hook
from nycti.runtime import build_llm_client, build_nycti_bot
from nycti.startup import (
    MAX_DISCORD_START_RETRIES,
    compute_discord_start_backoff_seconds,
    is_retryable_discord_start_error,
)

LOGGER = logging.getLogger(__name__)


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def run() -> None:
    settings = Settings.from_env()
    if settings.maintenance_mode:
        LOGGER.warning("Maintenance mode: database and Discord workers are not started.")
        await asyncio.Event().wait()
        return
    configure_io_workers(settings.io_max_workers)
    database = Database(settings)
    llm_client = build_llm_client(settings, database)
    for attempt in range(1, MAX_DISCORD_START_RETRIES + 1):
        bot = build_nycti_bot(settings=settings, database=database, llm_client=llm_client)
        try:
            with resource_profile_hook(bot):
                async with bot:
                    await bot.start(settings.discord_token)
            return
        except Exception as exc:
            if not is_retryable_discord_start_error(exc) or attempt >= MAX_DISCORD_START_RETRIES:
                raise
            backoff_seconds = compute_discord_start_backoff_seconds(attempt)
            LOGGER.warning(
                "Discord startup hit a temporary rate limit or edge block (attempt %s/%s). Retrying in %s seconds.",
                attempt, MAX_DISCORD_START_RETRIES, backoff_seconds,
            )
            await asyncio.sleep(backoff_seconds)


def main() -> None:
    configure_logging()
    asyncio.run(run())


if __name__ == "__main__":
    main()
