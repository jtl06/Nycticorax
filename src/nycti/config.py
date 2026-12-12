from __future__ import annotations

import os
import logging
from dataclasses import dataclass, field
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


def _parse_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be an integer.") from exc


def _parse_clamped_int(
    env: Mapping[str, str],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = _parse_int(env, key, default)
    if value < minimum:
        LOGGER.warning("%s=%s is below the supported minimum; using %s.", key, value, minimum)
        return minimum
    if value > maximum:
        LOGGER.warning("%s=%s is above the supported maximum; using %s.", key, value, maximum)
        return maximum
    return value


def _parse_optional_int(env: Mapping[str, str], key: str) -> int | None:
    raw = env.get(key, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be an integer.") from exc


def _parse_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a float.") from exc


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


def _parse_model_token_budgets(
    env: Mapping[str, str],
    key: str,
) -> tuple[tuple[str, int], ...]:
    budgets: list[tuple[str, int]] = []
    seen_models: set[str] = set()
    for part in _parse_csv(env, key):
        model, separator, raw_limit = part.partition("=")
        model = model.strip()
        raw_limit = raw_limit.strip()
        if not separator or not model or not raw_limit:
            raise ConfigurationError(
                f"{key} must be a comma-separated list of model=positive-integer pairs."
            )
        try:
            limit = int(raw_limit)
        except ValueError as exc:
            raise ConfigurationError(
                f"{key} must be a comma-separated list of model=positive-integer pairs."
            ) from exc
        if limit <= 0:
            raise ConfigurationError(f"{key} token limits must be positive integers.")
        if model in seen_models:
            raise ConfigurationError(f"{key} contains duplicate model {model!r}.")
        seen_models.add(model)
        budgets.append((model, limit))
    return tuple(budgets)


def _parse_positive_int_csv(env: Mapping[str, str], key: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in _parse_csv(env, key):
        try:
            value = int(part)
        except ValueError as exc:
            raise ConfigurationError(f"{key} must be a comma-separated list of integers.") from exc
        if value <= 0:
            raise ConfigurationError(f"{key} values must be positive integers.")
        if value not in values:
            values.append(value)
    return tuple(values)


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


@dataclass(slots=True)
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
    discord_ambient_cooldown_seconds: int = 30
    persist_bad_bot_diagnostics: bool = False
    emoji_auto_import_limit: int = 20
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
    channel_context_limit: int = 12
    memory_retrieval_limit: int = 6
    memory_confidence_half_life_days: int = 365
    memory_consolidation_min_memories: int = 6
    memory_consolidation_cooldown_seconds: int = 21600
    memory_user_snapshot_max_chars: int = 2400
    memory_guild_snapshot_max_chars: int = 2200
    memory_retention_never_retrieved_days: int = 180
    memory_retention_stale_retrieved_days: int = 365
    procedural_memory_enabled: bool = True
    max_completion_tokens: int = 700
    reminder_poll_seconds: int = 60
    browser_tool_enabled: bool = False
    browser_tool_timeout_seconds: float = 20.0
    browser_tool_headless: bool = True
    browser_tool_allow_headed: bool = False
    python_tool_enabled: bool = True
    python_tool_timeout_seconds: float = 3.0
    python_tool_max_output_chars: int = 4000
    youtube_transcript_enabled: bool = True
    youtube_transcript_timeout_seconds: float = 10.0
    youtube_transcript_max_chars: int = 6000
    database_pool_size: int = 2
    database_max_overflow: int = 13
    resource_profile_interval_seconds: int = 300
    io_max_workers: int = 0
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
        for name, value, minimum, maximum in (
            ("IO_MAX_WORKERS", self.io_max_workers, 0, 32),
            ("DATABASE_POOL_SIZE", self.database_pool_size, 1, 20),
            ("DATABASE_MAX_OVERFLOW", self.database_max_overflow, 0, 30),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ConfigurationError(f"{name} must be between {minimum} and {maximum}.")
        if not 0 <= self.emoji_auto_import_limit <= 20:
            raise ConfigurationError("EMOJI_AUTO_IMPORT_LIMIT must be between 0 and 20.")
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
        if self.channel_context_limit < 3 or self.channel_context_limit > 20:
            raise ConfigurationError("CHANNEL_CONTEXT_LIMIT must be between 3 and 20.")
        if self.memory_retrieval_limit < 1 or self.memory_retrieval_limit > 12:
            raise ConfigurationError("MEMORY_RETRIEVAL_LIMIT must be between 1 and 12.")
        if self.memory_confidence_half_life_days < 30 or self.memory_confidence_half_life_days > 3650:
            raise ConfigurationError("MEMORY_CONFIDENCE_HALF_LIFE_DAYS must be between 30 and 3650.")
        if self.memory_consolidation_min_memories < 3 or self.memory_consolidation_min_memories > 50:
            raise ConfigurationError("MEMORY_CONSOLIDATION_MIN_MEMORIES must be between 3 and 50.")
        if self.memory_consolidation_cooldown_seconds < 3600 or self.memory_consolidation_cooldown_seconds > 604800:
            raise ConfigurationError(
                "MEMORY_CONSOLIDATION_COOLDOWN_SECONDS must be between 3600 and 604800."
            )
        for key, value in (
            ("MEMORY_USER_SNAPSHOT_MAX_CHARS", self.memory_user_snapshot_max_chars),
            ("MEMORY_GUILD_SNAPSHOT_MAX_CHARS", self.memory_guild_snapshot_max_chars),
        ):
            if value < 600 or value > 8000:
                raise ConfigurationError(f"{key} must be between 600 and 8000.")
        if (
            self.memory_retention_never_retrieved_days < 30
            or self.memory_retention_never_retrieved_days > 3650
        ):
            raise ConfigurationError(
                "MEMORY_RETENTION_NEVER_RETRIEVED_DAYS must be between 30 and 3650."
            )
        if (
            self.memory_retention_stale_retrieved_days
            < self.memory_retention_never_retrieved_days
            or self.memory_retention_stale_retrieved_days > 3650
        ):
            raise ConfigurationError(
                "MEMORY_RETENTION_STALE_RETRIEVED_DAYS must be between "
                "MEMORY_RETENTION_NEVER_RETRIEVED_DAYS and 3650."
            )
        if self.max_completion_tokens < 64 or self.max_completion_tokens > 8192:
            raise ConfigurationError("MAX_COMPLETION_TOKENS must be between 64 and 8192.")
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
        if self.reminder_poll_seconds < 30 or self.reminder_poll_seconds > 300:
            raise ConfigurationError("REMINDER_POLL_SECONDS must be between 30 and 300.")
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
        if self.discord_ambient_cooldown_seconds < 1 or self.discord_ambient_cooldown_seconds > 3600:
            raise ConfigurationError(
                "DISCORD_AMBIENT_COOLDOWN_SECONDS must be between 1 and 3600."
            )
        if self.tavily_search_depth not in {"ultra-fast", "fast", "basic", "advanced"}:
            raise ConfigurationError("TAVILY_SEARCH_DEPTH must be one of: ultra-fast, fast, basic, advanced.")
        if self.browser_tool_timeout_seconds < 5 or self.browser_tool_timeout_seconds > 120:
            raise ConfigurationError("BROWSER_TOOL_TIMEOUT_SECONDS must be between 5 and 120.")
        if self.python_tool_timeout_seconds < 1 or self.python_tool_timeout_seconds > 10:
            raise ConfigurationError("PYTHON_TOOL_TIMEOUT_SECONDS must be between 1 and 10.")
        if self.python_tool_max_output_chars < 500 or self.python_tool_max_output_chars > 12000:
            raise ConfigurationError("PYTHON_TOOL_MAX_OUTPUT_CHARS must be between 500 and 12000.")
        if self.youtube_transcript_timeout_seconds < 3 or self.youtube_transcript_timeout_seconds > 30:
            raise ConfigurationError("YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS must be between 3 and 30.")
        if self.youtube_transcript_max_chars < 1000 or self.youtube_transcript_max_chars > 20000:
            raise ConfigurationError("YOUTUBE_TRANSCRIPT_MAX_CHARS must be between 1000 and 20000.")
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
        guild_id = source.get("DISCORD_GUILD_ID", "").strip()
        if guild_id:
            try:
                parsed_guild_id = int(guild_id)
            except ValueError as exc:
                raise ConfigurationError("DISCORD_GUILD_ID must be an integer.") from exc
        else:
            parsed_guild_id = None
        return cls(
            discord_token=_require(source, "DISCORD_TOKEN"),
            openai_api_key=_require(source, "OPENAI_API_KEY"),
            database_url=_normalize_database_url(_require(source, "DATABASE_URL")),
            database_pool_size=_parse_int(source, "DATABASE_POOL_SIZE", 2),
            database_max_overflow=_parse_int(source, "DATABASE_MAX_OVERFLOW", 13),
            resource_profile_interval_seconds=_parse_int(source, "RESOURCE_PROFILE_INTERVAL_SECONDS", 300),
            io_max_workers=_parse_int(source, "IO_MAX_WORKERS", 0),
            sqlite_backup=BackupConfig.from_env(source),
            maintenance_mode=_parse_bool(source, "NYCTI_MAINTENANCE_MODE", False),
            openai_base_url=source.get("OPENAI_BASE_URL", "").strip() or None,
            openai_fallback_api_key=source.get("OPENAI_FALLBACK_API_KEY", "").strip() or None,
            openai_fallback_base_url=source.get("OPENAI_FALLBACK_BASE_URL", "").strip() or None,
            openai_fallback_chat_model=source.get("OPENAI_FALLBACK_CHAT_MODEL", "").strip() or None,
            openai_embedding_api_key=source.get("OPENAI_EMBEDDING_API_KEY", "").strip() or None,
            openai_embedding_base_url=source.get("OPENAI_EMBEDDING_BASE_URL", "").strip() or None,
            twelve_data_api_key=source.get("TWELVE_DATA_API_KEY", "").strip() or None,
            twelve_data_base_url=source.get("TWELVE_DATA_BASE_URL", "https://api.twelvedata.com").strip() or "https://api.twelvedata.com",
            tavily_api_key=source.get("TAVILY_API_KEY", "").strip() or None,
            tavily_search_depth=source.get("TAVILY_SEARCH_DEPTH", "basic").strip().lower() or "basic",
            discord_guild_id=parsed_guild_id,
            emoji_auto_import_limit=_parse_int(source, "EMOJI_AUTO_IMPORT_LIMIT", 20),
            emoji_learning_enabled=_parse_bool(source, "EMOJI_LEARNING_ENABLED", True),
            discord_admin_user_id=_parse_optional_int(source, "DISCORD_ADMIN_USER_ID"),
            error_debug_channel_id=_parse_optional_int(source, "ERROR_DEBUG_CHANNEL_ID"),
            discord_invocation_modes=_parse_invocation_modes(source),
            discord_invocation_name=(
                source.get("DISCORD_INVOCATION_NAME", "Nycti").strip() or "Nycti"
            ),
            discord_ambient_channel_ids=_parse_positive_int_csv(
                source,
                "DISCORD_AMBIENT_CHANNEL_IDS",
            ),
            discord_ambient_cooldown_seconds=_parse_int(
                source,
                "DISCORD_AMBIENT_COOLDOWN_SECONDS",
                30,
            ),
            persist_bad_bot_diagnostics=_parse_bool(
                source,
                "PERSIST_BAD_BOT_DIAGNOSTICS",
                False,
            ),
            openai_chat_model=source.get("OPENAI_CHAT_MODEL", "gpt-4.1-mini").strip() or "gpt-4.1-mini",
            anthropic_api_key=source.get("ANTHROPIC_API_KEY", "").strip(),
            anthropic_credit_usd=_parse_int(source, "ANTHROPIC_CREDIT", 0),
            anthropic_chat_profile=source.get("ANTHROPIC_CHAT_PROFILE", "").strip(),
            openai_quick_model=source.get("OPENAI_QUICK_MODEL", "").strip() or None,
            openai_deep_model=source.get("OPENAI_DEEP_MODEL", "").strip() or None,
            openai_chat_model_fallbacks=_parse_csv(source, "OPENAI_CHAT_MODEL_FALLBACKS"),
            openai_daily_token_budgets=_parse_model_token_budgets(
                source,
                "OPENAI_DAILY_TOKEN_BUDGETS",
            ),
            openai_daily_token_fallback_model=(
                source.get("OPENAI_DAILY_TOKEN_FALLBACK_MODEL", "").strip() or None
            ),
            openai_daily_token_fallback_reasoning_effort=(
                source.get("OPENAI_DAILY_TOKEN_FALLBACK_REASONING_EFFORT", "").strip().lower()
                or None
            ),
            openai_memory_model=(
                source.get("OPENAI_MEMORY_MODEL", "").strip()
                or source.get("OPENAI_EFFICIENCY_MODEL", "").strip()
                or "gpt-4.1-nano"
            ),
            openai_reasoning_effort=source.get("OPENAI_REASONING_EFFORT", "").strip().lower() or None,
            openai_efficiency_reasoning_effort=(
                source.get("OPENAI_EFFICIENCY_REASONING_EFFORT", "").strip().lower() or None
            ),
            openai_service_tier=(
                source.get("OPENAI_SERVICE_TIER", "").strip().lower() or None
            ),
            openai_vision_model=source.get("OPENAI_VISION_MODEL", "").strip() or None,
            openai_embedding_model=source.get("OPENAI_EMBEDDING_MODEL", "").strip() or None,
            memory_confidence_threshold=_parse_float(
                source, "MEMORY_CONFIDENCE_THRESHOLD", 0.78
            ),
            channel_context_limit=_parse_int(source, "CHANNEL_CONTEXT_LIMIT", 12),
            memory_retrieval_limit=_parse_int(source, "MEMORY_RETRIEVAL_LIMIT", 6),
            memory_confidence_half_life_days=_parse_int(
                source, "MEMORY_CONFIDENCE_HALF_LIFE_DAYS", 365
            ),
            memory_consolidation_min_memories=_parse_int(
                source, "MEMORY_CONSOLIDATION_MIN_MEMORIES", 6
            ),
            memory_consolidation_cooldown_seconds=_parse_int(
                source, "MEMORY_CONSOLIDATION_COOLDOWN_SECONDS", 21600
            ),
            memory_user_snapshot_max_chars=_parse_int(
                source, "MEMORY_USER_SNAPSHOT_MAX_CHARS", 2400
            ),
            memory_guild_snapshot_max_chars=_parse_int(
                source, "MEMORY_GUILD_SNAPSHOT_MAX_CHARS", 2200
            ),
            memory_retention_never_retrieved_days=_parse_int(
                source, "MEMORY_RETENTION_NEVER_RETRIEVED_DAYS", 180
            ),
            memory_retention_stale_retrieved_days=_parse_int(
                source, "MEMORY_RETENTION_STALE_RETRIEVED_DAYS", 365
            ),
            procedural_memory_enabled=_parse_bool(
                source,
                "PROCEDURAL_MEMORY_ENABLED",
                True,
            ),
            max_completion_tokens=_parse_clamped_int(
                source,
                "MAX_COMPLETION_TOKENS",
                700,
                minimum=64,
                maximum=8192,
            ),
            reminder_poll_seconds=_parse_int(source, "REMINDER_POLL_SECONDS", 60),
            browser_tool_enabled=_parse_bool(source, "BROWSER_TOOL_ENABLED", False),
            browser_tool_timeout_seconds=_parse_float(source, "BROWSER_TOOL_TIMEOUT_SECONDS", 20.0),
            browser_tool_headless=_parse_bool(source, "BROWSER_TOOL_HEADLESS", True),
            browser_tool_allow_headed=_parse_bool(source, "BROWSER_TOOL_ALLOW_HEADED", False),
            python_tool_enabled=_parse_bool(source, "PYTHON_TOOL_ENABLED", True),
            python_tool_timeout_seconds=_parse_float(source, "PYTHON_TOOL_TIMEOUT_SECONDS", 3.0),
            python_tool_max_output_chars=_parse_int(source, "PYTHON_TOOL_MAX_OUTPUT_CHARS", 4000),
            youtube_transcript_enabled=_parse_bool(source, "YOUTUBE_TRANSCRIPT_ENABLED", True),
            youtube_transcript_timeout_seconds=_parse_float(source, "YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS", 10.0),
            youtube_transcript_max_chars=_parse_int(source, "YOUTUBE_TRANSCRIPT_MAX_CHARS", 6000),
        )
