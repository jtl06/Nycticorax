from __future__ import annotations

import os
import logging
from dataclasses import dataclass, field, fields
from typing import Mapping

from nycti.discord.invocation import InvocationMode
from nycti.db.backup_config import BackupConfig

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional during bare test runs
    load_dotenv = None


class ConfigurationError(ValueError):
    pass


LOGGER = logging.getLogger(__name__)


def _load_dotenv() -> None:
    if load_dotenv is not None:
        load_dotenv()


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigurationError(f"Missing required environment variable: {key}")
    return value


def _bounded(default, minimum: int, maximum: int, *, clamp_env: bool = False):
    return field(default=default, metadata={"bounds": (minimum, maximum), "clamp_env": clamp_env})


def _number(env: Mapping[str, str], key: str, default: int | float | None):
    raw = env.get(key, "")
    if not raw or (default is None and not raw.strip()):
        return default
    try:
        return float(raw) if isinstance(default, float) else int(raw)
    except ValueError as exc:
        expected = "a float" if isinstance(default, float) else "an integer"
        raise ConfigurationError(f"{key} must be {expected}.") from exc


def _parse_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{key} must be a boolean (true/false).")


def _parse_csv(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    raw = env.get(key, "")
    if not raw.strip():
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _parse_model_token_budgets(env: Mapping[str, str], key: str) -> tuple[tuple[str, int], ...]:
    try:
        return tuple((model.strip(), int(limit)) for model, _, limit in
                     (part.partition("=") for part in _parse_csv(env, key)))
    except ValueError as exc:
        raise ConfigurationError(f"{key} must contain model=positive-integer pairs.") from exc


def _parse_positive_int_csv(env: Mapping[str, str], key: str) -> tuple[int, ...]:
    try:
        return tuple(dict.fromkeys(map(int, _parse_csv(env, key))))
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a comma-separated list of integers.") from exc


def _parse_invocation_modes(env: Mapping[str, str]) -> tuple[str, ...]:
    raw_modes = _parse_csv(env, "DISCORD_INVOCATION_MODES") or (
        InvocationMode.MENTION_REPLY.value,
    )
    return tuple(mode.lower().replace("-", "_") for mode in raw_modes)


def _normalize_database_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    return url


@dataclass(slots=True, repr=False)
class Settings:
    discord_token: str
    openai_api_key: str
    database_url: str
    openai_base_url: str | None = None
    openai_fallback_api_key: str | None = None
    openai_fallback_base_url: str | None = None
    openai_fallback_chat_model: str | None = None
    openai_embedding_api_key: str | None = None
    openai_embedding_base_url: str | None = None
    twelve_data_api_key: str | None = None
    twelve_data_base_url: str = "https://api.twelvedata.com"
    tavily_api_key: str | None = None
    tavily_search_depth: str = "basic"
    discord_guild_id: int | None = None
    discord_admin_user_id: int | None = None
    error_debug_channel_id: int | None = None
    discord_invocation_modes: tuple[str, ...] = (InvocationMode.MENTION_REPLY.value,)
    discord_invocation_name: str = "Nycti"
    discord_ambient_channel_ids: tuple[int, ...] = ()
    discord_ambient_cooldown_seconds: int = _bounded(30, 1, 3600)
    persist_bad_bot_diagnostics: bool = False
    emoji_auto_import_limit: int = _bounded(20, 0, 20)
    emoji_learning_enabled: bool = True
    openai_chat_model: str = "gpt-4.1-mini"
    openai_quick_model: str | None = None
    openai_deep_model: str | None = None
    openai_chat_model_fallbacks: tuple[str, ...] = ()
    openai_daily_token_budgets: tuple[tuple[str, int], ...] = ()
    openai_daily_token_fallback_model: str | None = None
    openai_daily_token_fallback_reasoning_effort: str | None = None
    openai_memory_model: str = "gpt-4.1-nano"
    openai_reasoning_effort: str | None = None
    openai_efficiency_reasoning_effort: str | None = None
    openai_service_tier: str | None = None
    openai_vision_model: str | None = None
    openai_embedding_model: str | None = None
    memory_confidence_threshold: float = 0.78
    channel_context_limit: int = _bounded(12, 3, 20)
    memory_retrieval_limit: int = _bounded(6, 1, 12)
    memory_confidence_half_life_days: int = _bounded(365, 30, 3650)
    memory_consolidation_min_memories: int = _bounded(6, 3, 50)
    memory_consolidation_cooldown_seconds: int = _bounded(21600, 3600, 604800)
    memory_user_snapshot_max_chars: int = _bounded(2400, 600, 8000)
    memory_guild_snapshot_max_chars: int = _bounded(2200, 600, 8000)
    memory_retention_never_retrieved_days: int = _bounded(180, 30, 3650)
    memory_retention_stale_retrieved_days: int = 365
    procedural_memory_enabled: bool = True
    max_completion_tokens: int = _bounded(700, 64, 8192, clamp_env=True)
    reminder_poll_seconds: int = _bounded(60, 30, 300)
    browser_tool_enabled: bool = False
    browser_tool_timeout_seconds: float = _bounded(20.0, 5, 120)
    browser_tool_headless: bool = True
    browser_tool_allow_headed: bool = False
    python_tool_enabled: bool = True
    python_tool_timeout_seconds: float = _bounded(3.0, 1, 10)
    python_tool_max_output_chars: int = _bounded(4000, 500, 12000)
    youtube_transcript_enabled: bool = True
    youtube_transcript_timeout_seconds: float = _bounded(10.0, 3, 30)
    youtube_transcript_max_chars: int = _bounded(6000, 1000, 20000)
    database_pool_size: int = _bounded(2, 1, 20)
    database_max_overflow: int = _bounded(13, 0, 30)
    resource_profile_interval_seconds: int = 300
    io_max_workers: int = _bounded(0, 0, 32)
    sqlite_backup: BackupConfig | None = None
    maintenance_mode: bool = False
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_credit_usd: int = 0
    anthropic_chat_profile: str = ""

    def __post_init__(self) -> None:
        if self.anthropic_chat_profile not in ("", "opus-medium", "fable-low-fast"):
            raise ConfigurationError("Invalid ANTHROPIC_CHAT_PROFILE")
        if self.anthropic_chat_profile and (not self.anthropic_api_key or self.anthropic_credit_usd <= 0):
            raise ConfigurationError("Claude requires ANTHROPIC_API_KEY and positive ANTHROPIC_CREDIT")
        if self.sqlite_backup is not None:
            from sqlalchemy.engine import make_url

            backup_url = make_url(self.database_url)
            if (backup_url.get_backend_name() != "sqlite"
                    or backup_url.database in (None, "", ":memory:")):
                raise ConfigurationError("SQLITE_BACKUP_ENABLED requires a file-backed SQLite DATABASE_URL.")
        interval = self.resource_profile_interval_seconds
        if (isinstance(interval, bool) or not isinstance(interval, int)
                or (interval != 0 and not 60 <= interval <= 3600)):
            raise ConfigurationError("RESOURCE_PROFILE_INTERVAL_SECONDS must be 0 or between 60 and 3600.")
        for option in fields(self):
            if bounds := option.metadata.get("bounds"):
                value = getattr(self, option.name)
                minimum, maximum = bounds
                if type(value) is bool or (type(option.default) is int and not isinstance(value, int)) or not minimum <= value <= maximum:
                    raise ConfigurationError(f"{option.name.upper()} must be between {minimum} and {maximum}.")
        fallback_values = (
            self.openai_fallback_api_key,
            self.openai_fallback_base_url,
            self.openai_fallback_chat_model,
        )
        if any(fallback_values) and not all(fallback_values):
            raise ConfigurationError(
                "OPENAI_FALLBACK_API_KEY, OPENAI_FALLBACK_BASE_URL, and "
                "OPENAI_FALLBACK_CHAT_MODEL must be configured together."
            )
        if self.memory_confidence_threshold <= 0 or self.memory_confidence_threshold > 1:
            raise ConfigurationError("MEMORY_CONFIDENCE_THRESHOLD must be between 0 and 1.")
        if (
            self.memory_retention_stale_retrieved_days
            < self.memory_retention_never_retrieved_days
            or self.memory_retention_stale_retrieved_days > 3650
        ):
            raise ConfigurationError(
                "MEMORY_RETENTION_STALE_RETRIEVED_DAYS must be between "
                "MEMORY_RETENTION_NEVER_RETRIEVED_DAYS and 3650."
            )
        if self.openai_daily_token_budgets:
            budgeted_models: set[str] = set()
            for model, limit in self.openai_daily_token_budgets:
                if not model.strip() or not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
                    raise ConfigurationError(
                        "OPENAI_DAILY_TOKEN_BUDGETS must contain model=positive-integer pairs."
                    )
                if model in budgeted_models:
                    raise ConfigurationError(
                        f"OPENAI_DAILY_TOKEN_BUDGETS contains duplicate model {model!r}."
                    )
                budgeted_models.add(model)
            if not self.openai_daily_token_fallback_model:
                raise ConfigurationError(
                    "OPENAI_DAILY_TOKEN_FALLBACK_MODEL is required when "
                    "OPENAI_DAILY_TOKEN_BUDGETS is configured."
                )
            if self.openai_daily_token_fallback_model in budgeted_models:
                raise ConfigurationError(
                    "OPENAI_DAILY_TOKEN_FALLBACK_MODEL must not also have a daily token budget."
                )
            if self.openai_daily_token_fallback_reasoning_effort is None:
                self.openai_daily_token_fallback_reasoning_effort = "high"
        supported_reasoning_efforts = {"minimal", "low", "medium", "high"}
        for key, value in (
            ("OPENAI_REASONING_EFFORT", self.openai_reasoning_effort),
            ("OPENAI_EFFICIENCY_REASONING_EFFORT", self.openai_efficiency_reasoning_effort),
            (
                "OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT",
                self.openai_daily_token_fallback_reasoning_effort,
            ),
        ):
            if value is not None and value not in supported_reasoning_efforts:
                allowed = ", ".join(sorted(supported_reasoning_efforts))
                raise ConfigurationError(f"{key} must be one of: {allowed}.")
        if self.openai_service_tier not in {None, "default", "fast", "priority"}:
            raise ConfigurationError(
                "OPENAI_SERVICE_TIER must be one of: default, fast, priority."
            )
        supported_invocation_modes = {mode.value for mode in InvocationMode}
        configured_invocation_modes = set(self.discord_invocation_modes)
        unknown_invocation_modes = configured_invocation_modes - supported_invocation_modes
        if not configured_invocation_modes or unknown_invocation_modes:
            allowed = ", ".join(sorted(supported_invocation_modes))
            raise ConfigurationError(f"DISCORD_INVOCATION_MODES must contain only: {allowed}.")
        if not self.discord_invocation_name.strip() or len(self.discord_invocation_name) > 64:
            raise ConfigurationError("DISCORD_INVOCATION_NAME must be between 1 and 64 characters.")
        if (
            InvocationMode.AMBIENT.value in configured_invocation_modes
            and not self.discord_ambient_channel_ids
        ):
            raise ConfigurationError(
                "DISCORD_AMBIENT_CHANNEL_IDS is required when ambient invocation is enabled."
            )
        if any(
            not isinstance(channel_id, int)
            or isinstance(channel_id, bool)
            or channel_id <= 0
            for channel_id in self.discord_ambient_channel_ids
        ):
            raise ConfigurationError(
                "DISCORD_AMBIENT_CHANNEL_IDS values must be positive integers."
            )
        if self.tavily_search_depth not in {"ultra-fast", "fast", "basic", "advanced"}:
            raise ConfigurationError("TAVILY_SEARCH_DEPTH must be one of: ultra-fast, fast, basic, advanced.")
        supported_prefixes = (
            "postgresql+psycopg://",
            "sqlite+aiosqlite:///",
            "sqlite:///",
        )
        if not self.database_url.startswith(supported_prefixes):
            raise ConfigurationError(
                "DATABASE_URL must start with postgresql+psycopg://, postgresql://, postgres://, or sqlite:///."
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        _load_dotenv()
        source = os.environ if env is None else env
        values: dict[str, object] = {
            "discord_token": _require(source, "DISCORD_TOKEN"),
            "openai_api_key": _require(source, "OPENAI_API_KEY"),
            "database_url": _normalize_database_url(_require(source, "DATABASE_URL")),
            "sqlite_backup": BackupConfig.from_env(source),
            "maintenance_mode": _parse_bool(source, "NYCTI_MAINTENANCE_MODE", False),
            "anthropic_credit_usd": _number(source, "ANTHROPIC_CREDIT", 0),
            "discord_guild_id": _number(source, "DISCORD_GUILD_ID", None),
            "discord_admin_user_id": _number(source, "DISCORD_ADMIN_USER_ID", None),
            "error_debug_channel_id": _number(source, "ERROR_DEBUG_CHANNEL_ID", None),
            "discord_invocation_modes": _parse_invocation_modes(source),
            "discord_ambient_channel_ids": _parse_positive_int_csv(source, "DISCORD_AMBIENT_CHANNEL_IDS"),
            "openai_chat_model_fallbacks": _parse_csv(source, "OPENAI_CHAT_MODEL_FALLBACKS"),
            "openai_daily_token_budgets": _parse_model_token_budgets(source, "OPENAI_DAILY_TOKEN_BUDGETS"),
        }
        # Ordinary scalar options use the dataclass name and default. Keep aliases,
        # credentials with special validation, and non-scalar parsers explicit above.
        parsers = {bool: _parse_bool, int: _number, float: _number}
        for option in fields(cls):
            name = option.name
            if name in values:
                continue
            key = name.upper()
            default = option.default
            if type(default) in parsers:
                value = parsers[type(default)](source, key, default)
                if option.metadata.get("clamp_env"):
                    lower, upper = option.metadata["bounds"]
                    if not lower <= value <= upper:
                        clamped = min(upper, max(lower, value))
                        LOGGER.warning("%s=%s outside supported bounds; using %s.", key, value, clamped)
                        value = clamped
                values[name] = value
            elif default is None or isinstance(default, str):
                value = source.get(key, "").strip()
                if name == "openai_memory_model" and not value:
                    value = source.get("OPENAI_EFFICIENCY_MODEL", "").strip()
                if name.endswith("_reasoning_effort") or name in {"tavily_search_depth", "openai_service_tier"}:
                    value = value.lower()
                values[name] = value or default
            else:
                raise TypeError(f"Missing environment parser for {name}")
        return cls(**values)
