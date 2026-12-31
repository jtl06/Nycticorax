import unittest
from unittest.mock import patch
from typing import Any

from nycti.config import ConfigurationError, Settings

BASE_ENV = {"DISCORD_TOKEN": "discord-token", "OPENAI_API_KEY": "openai-key", "DATABASE_URL": "sqlite:///tmp.db"}
DAILY_BUDGET = {"OPENAI_DAILY_TOKEN_BUDGETS": "gpt-5.6-terra=1000000"}


def _settings(**overrides: str | None) -> Settings:
    """Build settings from a fresh env; an override of None removes that key."""
    env = {**BASE_ENV, **overrides}
    return Settings.from_env({key: value for key, value in env.items() if value is not None})


LoadCase = tuple[str, dict[str, str], dict[str, Any]]
RejectCase = tuple[str, dict[str, str | None], str | None]


class ConfigValidationTests(unittest.TestCase):
    def test_explicit_settings_do_not_load_or_mutate_the_live_environment(self):
        with patch("nycti.config._load_dotenv") as load:
            settings = Settings.from_env(BASE_ENV, overrides={"OPENAI_CHAT_MODEL": "example"})
        load.assert_not_called()
        self.assertEqual(settings.openai_chat_model, "example")
        self.assertNotIn("OPENAI_CHAT_MODEL", BASE_ENV)

    def test_env_aliases_blank_values_and_secret_repr(self) -> None:
        env = dict(BASE_ENV, OPENAI_MEMORY_MODEL="preferred", OPENAI_EFFICIENCY_MODEL=" fallback ",
                   NYCTI_MAINTENANCE_MODE=" on ", ANTHROPIC_CREDIT="123", ANTHROPIC_API_KEY="fixture-secret")
        settings = Settings.from_env(env, overrides={
            "OPENAI_MEMORY_MODEL": " ", "DISCORD_GUILD_ID": " ", "DISCORD_ADMIN_USER_ID": "0",
            "DISCORD_INVOCATION_MODES": " , ", "PYTHON_TOOL_ENABLED": "", "CHANNEL_CONTEXT_LIMIT": "",
        })
        self.assertEqual(settings.openai_memory_model, "fallback")
        self.assertTrue(settings.maintenance_mode)
        self.assertEqual(settings.anthropic_credit_usd, 123)
        self.assertIsNone(settings.discord_guild_id)
        self.assertEqual(settings.discord_admin_user_id, 0)
        self.assertEqual(settings.discord_invocation_modes, ("mention_reply",))
        self.assertTrue(settings.python_tool_enabled)
        self.assertEqual(settings.channel_context_limit, 12)
        for secret in ("discord-token", "openai-key", "fixture-secret"):
            self.assertNotIn(secret, repr(settings))
        for key in ("DISCORD_TOKEN", "CHANNEL_CONTEXT_LIMIT", "PYTHON_TOOL_ENABLED", "PYTHON_TOOL_TIMEOUT_SECONDS"):
            with self.subTest(key), self.assertRaisesRegex(ConfigurationError, key):
                _settings(**{key: " "})

    def assert_loads(self, cases: tuple[LoadCase, ...]) -> None:
        for name, env, expected in cases:
            with self.subTest(case=name):
                settings = _settings(**env)
                for attr, value in expected.items():
                    self.assertEqual(getattr(settings, attr), value, attr)

    def assert_rejects(self, cases: tuple[RejectCase, ...]) -> None:
        for name, env, pattern in cases:
            with self.subTest(case=name):
                if pattern is None:
                    with self.assertRaises(ConfigurationError):
                        _settings(**env)
                else:
                    with self.assertRaisesRegex(ConfigurationError, pattern):
                        _settings(**env)

    def test_valid_settings_load_defaults(self) -> None:
        settings = _settings()
        expected = {
            "channel_context_limit": 12, "memory_retrieval_limit": 6, "memory_confidence_half_life_days": 365,
            "memory_consolidation_min_memories": 6, "memory_consolidation_cooldown_seconds": 21600,
            "memory_user_snapshot_max_chars": 2400, "memory_guild_snapshot_max_chars": 2200,
            "memory_retention_never_retrieved_days": 180, "memory_retention_stale_retrieved_days": 365,
            "procedural_memory_enabled": False, "openai_chat_model": "gpt-4.1-mini", "openai_quick_model": None,
            "openai_deep_model": None, "openai_chat_model_fallbacks": (), "openai_daily_token_budgets": (),
            "openai_daily_token_fallback_model": None, "openai_daily_token_fallback_reasoning_effort": None,
            "openai_reasoning_effort": None, "openai_efficiency_reasoning_effort": None,
            "openai_service_tier": None, "discord_admin_user_id": None, "openai_vision_model": None,
            "openai_embedding_model": None, "openai_embedding_api_key": None, "openai_embedding_base_url": None,
            "twelve_data_api_key": None, "twelve_data_base_url": "https://api.twelvedata.com",
            "openai_base_url": None, "openai_fallback_api_key": None, "openai_fallback_base_url": None,
            "openai_fallback_chat_model": None, "exa_api_key": None, "tavily_api_key": None, "tavily_search_depth": "basic",
            "error_debug_channel_id": None, "discord_invocation_modes": ("mention_reply",),
            "discord_invocation_name": "Nycti", "persist_bad_bot_diagnostics": False,
            "reminder_poll_seconds": 60, "python_tool_enabled": True,
            "python_tool_timeout_seconds": 3.0, "python_tool_max_output_chars": 4000,
            "youtube_transcript_enabled": True, "youtube_transcript_timeout_seconds": 10.0,
            "youtube_transcript_max_chars": 6000,
        }
        for attr, value in expected.items():
            with self.subTest(attr=attr):
                self.assertEqual(getattr(settings, attr), value)

    def test_optional_discord_invocation_settings_load(self) -> None:
        settings = _settings(
            DISCORD_INVOCATION_MODES="mention-reply, explicit_name",
            DISCORD_INVOCATION_NAME="Owly",
        )
        self.assertEqual(settings.discord_invocation_modes, ("mention_reply", "explicit_name"))
        self.assertEqual(settings.discord_invocation_name, "Owly")

    def test_discord_operational_settings_load(self) -> None:
        self.assert_loads((
            ("admin user id", {"DISCORD_ADMIN_USER_ID": "900000240407364278"},
             {"discord_admin_user_id": 900000240407364278}),
            ("error debug channel id", {"ERROR_DEBUG_CHANNEL_ID": "900000096539163932"},
             {"error_debug_channel_id": 900000096539163932}),
            ("bad bot diagnostics explicit opt-in", {"PERSIST_BAD_BOT_DIAGNOSTICS": "true"},
             {"persist_bad_bot_diagnostics": True}),
            ("reminder poll seconds", {"REMINDER_POLL_SECONDS": "120"}, {"reminder_poll_seconds": 120}),
        ))

    def test_memory_lifecycle_settings_load(self) -> None:
        self.assert_loads((
            ("procedural memory opt-in", {"PROCEDURAL_MEMORY_ENABLED": "true"},
             {"procedural_memory_enabled": True}),
            ("lifecycle overrides", {
                "MEMORY_CONFIDENCE_HALF_LIFE_DAYS": "180", "MEMORY_CONSOLIDATION_MIN_MEMORIES": "8",
                "MEMORY_CONSOLIDATION_COOLDOWN_SECONDS": "7200", "MEMORY_USER_SNAPSHOT_MAX_CHARS": "3000",
                "MEMORY_GUILD_SNAPSHOT_MAX_CHARS": "2800", "MEMORY_RETENTION_NEVER_RETRIEVED_DAYS": "240",
                "MEMORY_RETENTION_STALE_RETRIEVED_DAYS": "480",
            }, {
                "memory_confidence_half_life_days": 180, "memory_consolidation_min_memories": 8,
                "memory_consolidation_cooldown_seconds": 7200, "memory_user_snapshot_max_chars": 3000,
                "memory_guild_snapshot_max_chars": 2800, "memory_retention_never_retrieved_days": 240,
                "memory_retention_stale_retrieved_days": 480,
            }),
        ))

    def test_memory_model_selection(self) -> None:
        self.assert_loads((
            ("explicit memory model overrides efficiency model",
             {"OPENAI_EFFICIENCY_MODEL": "cheap-model", "OPENAI_MEMORY_MODEL": "old-memory-model"},
             {"openai_memory_model": "old-memory-model"}),
            ("memory model inherits efficiency model", {"OPENAI_EFFICIENCY_MODEL": "cheap-model"},
             {"openai_memory_model": "cheap-model"}),
        ))

    def test_chat_model_settings_load(self) -> None:
        self.assert_loads((
            ("vision model", {"OPENAI_VISION_MODEL": "gpt-4.1-mini-vision"},
             {"openai_vision_model": "gpt-4.1-mini-vision"}),
            ("chat model fallbacks", {"OPENAI_CHAT_MODEL_FALLBACKS": "backup-a, backup-b , backup-c"},
             {"openai_chat_model_fallbacks": ("backup-a", "backup-b", "backup-c")}),
            ("answer profile models", {"OPENAI_QUICK_MODEL": "fast-model", "OPENAI_DEEP_MODEL": "rigorous-model"},
             {"openai_quick_model": "fast-model", "openai_deep_model": "rigorous-model"}),
            ("base url", {"OPENAI_BASE_URL": "https://api.sambanova.ai/v1"},
             {"openai_base_url": "https://api.sambanova.ai/v1"}),
        ))

    def test_reasoning_and_service_tier_settings_normalize(self) -> None:
        self.assert_loads((
            ("reasoning efforts", {
                "OPENAI_API_KEY": "official-openai-key", "OPENAI_REASONING_EFFORT": "HIGH",
                "OPENAI_EFFICIENCY_REASONING_EFFORT": "minimal",
            }, {"openai_reasoning_effort": "high", "openai_efficiency_reasoning_effort": "minimal"}),
            ("service tier", {"OPENAI_SERVICE_TIER": "FAST"}, {"openai_service_tier": "fast"}),
        ))

    def test_daily_model_token_budgets_load(self) -> None:
        self.assert_loads((
            ("explicit fallback effort", {
                "OPENAI_DAILY_TOKEN_BUDGETS": "gpt-5.6-terra=1000000, gpt-5.6-sol = 250000",
                "OPENAI_DAILY_TOKEN_FALLBACK_MODEL": "gpt-5.6-luna",
                "OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT": "HIGH",
            }, {
                "openai_daily_token_budgets": (("gpt-5.6-terra", 1_000_000), ("gpt-5.6-sol", 250_000)),
                "openai_daily_token_fallback_model": "gpt-5.6-luna",
                "openai_daily_token_fallback_reasoning_effort": "high",
            }),
            ("fallback effort defaults to high", {**DAILY_BUDGET, "OPENAI_DAILY_TOKEN_FALLBACK_MODEL": "gpt-5.6-luna"},
             {"openai_daily_token_fallback_reasoning_effort": "high"}),
        ))

    def test_optional_cross_provider_fallback_loads(self) -> None:
        settings = _settings(
            OPENAI_API_KEY="primary-key",
            OPENAI_FALLBACK_API_KEY="fallback-key",
            OPENAI_FALLBACK_BASE_URL="https://api.deepinfra.com/v1/openai",
            OPENAI_FALLBACK_CHAT_MODEL="moonshotai/Kimi-K2.5",
        )
        self.assertEqual(settings.openai_fallback_api_key, "fallback-key")
        self.assertEqual(settings.openai_fallback_base_url, "https://api.deepinfra.com/v1/openai")
        self.assertEqual(settings.openai_fallback_chat_model, "moonshotai/Kimi-K2.5")

    def test_embedding_settings_load(self) -> None:
        self.assert_loads((
            ("embedding model", {"OPENAI_EMBEDDING_MODEL": "text-embedding-3-large"},
             {"openai_embedding_model": "text-embedding-3-large"}),
            ("embedding api key", {"OPENAI_API_KEY": "chat-key", "OPENAI_EMBEDDING_API_KEY": "embed-key"},
             {"openai_embedding_api_key": "embed-key"}),
            ("embedding base url",
             {"OPENAI_API_KEY": "chat-key", "OPENAI_EMBEDDING_BASE_URL": "https://api.openai.com/v1"},
             {"openai_embedding_base_url": "https://api.openai.com/v1"}),
        ))

    def test_research_tool_settings_load(self) -> None:
        self.assert_loads((
            ("twelve data", {
                "TWELVE_DATA_API_KEY": "twelve-key", "TWELVE_DATA_BASE_URL": "https://api.twelvedata.example.com",
            }, {"twelve_data_api_key": "twelve-key", "twelve_data_base_url": "https://api.twelvedata.example.com"}),
            ("exa api key", {"EXA_API_KEY": "  example  "}, {"exa_api_key": "example"}),
            ("tavily api key", {"TAVILY_API_KEY": "tvly-test-key"}, {"tavily_api_key": "tvly-test-key"}),
            ("tavily search depth", {"TAVILY_SEARCH_DEPTH": "fast"}, {"tavily_search_depth": "fast"}),
        ))

    def test_runtime_tool_settings_load(self) -> None:
        self.assert_loads((
            ("python tool", {
                "PYTHON_TOOL_ENABLED": "true", "PYTHON_TOOL_TIMEOUT_SECONDS": "5",
                "PYTHON_TOOL_MAX_OUTPUT_CHARS": "9000",
            }, {"python_tool_enabled": True, "python_tool_timeout_seconds": 5.0, "python_tool_max_output_chars": 9000}),
            ("python tool disabled", {"PYTHON_TOOL_ENABLED": "false"}, {"python_tool_enabled": False}),
            ("youtube transcript", {
                "YOUTUBE_TRANSCRIPT_ENABLED": "false", "YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS": "15",
                "YOUTUBE_TRANSCRIPT_MAX_CHARS": "12000",
            }, {
                "youtube_transcript_enabled": False, "youtube_transcript_timeout_seconds": 15.0,
                "youtube_transcript_max_chars": 12000,
            }),
        ))

    def test_database_requires_an_explicit_sqlite_target(self) -> None:
        for scheme in ("sqlite", "sqlite+aiosqlite"):
            for path in (":memory:", "./local.db", "/data/nycti.db"):
                url = f"{scheme}:///{path}"
                self.assertEqual(_settings(DATABASE_URL=url).database_url, url)
        for url in ("postgres://host/db", "postgresql+psycopg://host/db", "sqlite:///", "sqlite:///?mode=ro"):
            with self.subTest(url=url), self.assertRaisesRegex(ConfigurationError, "DATABASE_URL"):
                _settings(DATABASE_URL=url)

    def test_max_completion_tokens_env_is_clamped(self) -> None:
        self.assert_loads((
            ("upper limit allowed", {"MAX_COMPLETION_TOKENS": "8192"}, {"max_completion_tokens": 8192}),
            ("above limit clamps", {"MAX_COMPLETION_TOKENS": "8193"}, {"max_completion_tokens": 8192}),
            ("below limit clamps", {"MAX_COMPLETION_TOKENS": "12"}, {"max_completion_tokens": 64}),
        ))

    def test_rejects_invalid_discord_invocation_settings(self) -> None:
        self.assert_rejects((
            ("retired mode", {"DISCORD_INVOCATION_MODES": "ambient"}, "DISCORD_INVOCATION_MODES"),
            ("unknown invocation mode", {"DISCORD_INVOCATION_MODES": "always_listen"}, "DISCORD_INVOCATION_MODES"),
        ))

    def test_rejects_invalid_discord_operational_settings(self) -> None:
        self.assert_rejects((
            ("missing required discord token", {"DISCORD_TOKEN": None}, None),
            ("non-numeric admin user id", {"DISCORD_ADMIN_USER_ID": "not-a-number"}, None),
            ("reminder poll below limit", {"REMINDER_POLL_SECONDS": "29"}, None),
        ))

    def test_rejects_out_of_range_memory_settings(self) -> None:
        self.assert_rejects((
            ("half life", {"MEMORY_CONFIDENCE_HALF_LIFE_DAYS": "29"}, None),
            ("consolidation min memories", {"MEMORY_CONSOLIDATION_MIN_MEMORIES": "2"}, None),
            ("consolidation cooldown", {"MEMORY_CONSOLIDATION_COOLDOWN_SECONDS": "3599"}, None),
            ("user snapshot chars", {"MEMORY_USER_SNAPSHOT_MAX_CHARS": "599"}, None),
            ("guild snapshot chars", {"MEMORY_GUILD_SNAPSHOT_MAX_CHARS": "8001"}, None),
            ("never retrieved retention", {"MEMORY_RETENTION_NEVER_RETRIEVED_DAYS": "29"}, None),
            ("stale retrieved retention", {"MEMORY_RETENTION_STALE_RETRIEVED_DAYS": "179"}, None),
            ("confidence threshold", {"MEMORY_CONFIDENCE_THRESHOLD": "1.5"}, None),
        ))

    def test_rejects_stale_retention_shorter_than_never_retrieved(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "MEMORY_RETENTION_STALE_RETRIEVED_DAYS"):
            _settings(MEMORY_RETENTION_NEVER_RETRIEVED_DAYS="365", MEMORY_RETENTION_STALE_RETRIEVED_DAYS="180")

    def test_rejects_invalid_model_settings(self) -> None:
        self.assert_rejects((
            ("unsupported reasoning effort", {"OPENAI_REASONING_EFFORT": "extreme"}, "OPENAI_REASONING_EFFORT"),
            ("unsupported service tier", {"OPENAI_SERVICE_TIER": "turbo"}, "OPENAI_SERVICE_TIER"),
            ("partial cross-provider fallback", {
                "OPENAI_API_KEY": "primary-key", "OPENAI_FALLBACK_BASE_URL": "https://api.deepinfra.com/v1/openai",
                "OPENAI_FALLBACK_CHAT_MODEL": "moonshotai/Kimi-K2.5",
            }, "must be configured together"),
        ))

    def test_daily_model_token_budget_requires_non_budgeted_fallback(self) -> None:
        self.assert_rejects((
            ("missing fallback", dict(DAILY_BUDGET), "OPENAI_DAILY_TOKEN_FALLBACK_MODEL is required"),
            ("budgeted fallback", {**DAILY_BUDGET, "OPENAI_DAILY_TOKEN_FALLBACK_MODEL": "gpt-5.6-terra"},
             "must not also have"),
        ))

    def test_rejects_invalid_daily_model_token_budget_values(self) -> None:
        fallback = {"OPENAI_DAILY_TOKEN_FALLBACK_MODEL": "gpt-5.6-luna"}
        budget_cases: tuple[RejectCase, ...] = tuple(
            (f"budget {value!r}", {"OPENAI_DAILY_TOKEN_BUDGETS": value, **fallback}, "OPENAI_DAILY_TOKEN_BUDGETS")
            for value in (
                "gpt-5.6-terra", "=1000000", "gpt-5.6-terra=zero", "gpt-5.6-terra=0",
                "gpt-5.6-terra=100,gpt-5.6-terra=200",
            )
        )
        self.assert_rejects(budget_cases + (
            ("unsupported fallback reasoning effort",
             {**DAILY_BUDGET, **fallback, "OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT": "extreme"},
             "OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT"),
        ))

    def test_rejects_invalid_tool_and_database_settings(self) -> None:
        self.assert_rejects((
            ("tavily search depth", {"TAVILY_SEARCH_DEPTH": "turbo"}, None),
            ("python tool enabled flag", {"PYTHON_TOOL_ENABLED": "maybe"}, None),
            ("youtube transcript enabled flag", {"YOUTUBE_TRANSCRIPT_ENABLED": "maybe"}, None),
            ("mysql database scheme", {"DATABASE_URL": "mysql://user:pass@host:3306/dbname"}, None),
        ))

    def test_direct_constructor_remains_strict(self) -> None:
        base: dict[str, Any] = {
            "discord_token": "discord-token", "openai_api_key": "openai-key", "database_url": "sqlite:///tmp.db",
        }
        cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("unsupported database", {"database_url": "postgresql://host/db"}, "DATABASE_URL"),
            ("max completion tokens above limit", {"max_completion_tokens": 8193}, ""),
            ("bool is not an int", {"io_max_workers": True}, "IO_MAX_WORKERS"),
            ("float is not an int", {"memory_retrieval_limit": 3.0}, "MEMORY_RETRIEVAL_LIMIT"),
            ("bool is not a timeout", {"python_tool_timeout_seconds": True}, "PYTHON_TOOL_TIMEOUT_SECONDS"),
            ("choice normalization is env-only", {"openai_service_tier": "FAST"}, "OPENAI_SERVICE_TIER"),
        )
        for name, kwargs, pattern in cases:
            with self.subTest(case=name), self.assertRaisesRegex(ConfigurationError, pattern):
                Settings(**(base | kwargs))


if __name__ == "__main__":
    unittest.main()
