"""Real, isolated SQLite sessions using the same transaction and schema setup as the bot."""

import unittest

from nycti.config import Settings
from nycti.db.session import Database


class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = Settings(discord_token="fake", openai_api_key="fake", database_url="sqlite:///:memory:")
        self.database = Database(self.settings)
        self.engine = self.database.engine
        self.addAsyncCleanup(self.engine.dispose)
        await self.database.init_models()
        self.sessions = self.database.session_factory
