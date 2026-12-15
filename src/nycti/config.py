from __future__ import annotations

import logging
import os
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, Callable, Mapping

from nycti.db.backup_config import BackupConfig
from nycti.discord.invocation import InvocationMode

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional during bare test runs
    load_dotenv = None

LOGGER = logging.getLogger(__name__)
Parser = Callable[[Mapping[str, str], str, Any], Any]
REASONING_EFFORTS = ("high", "low", "medium", "minimal")
DATABASE_PREFIXES = ("postgresql+psycopg://", "sqlite+aiosqlite:///", "sqlite:///")


class ConfigurationError(ValueError):
    pass


def _load_dotenv() -> None:
    if load_dotenv is not None:
        load_dotenv()


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _required(env: Mapping[str, str], key: str, default: Any) -> str:
    if value := env.get(key, "").strip():
        return value
    raise ConfigurationError(f"Missing required environment variable: {key}")


def _database_url(env: Mapping[str, str], key: str, default: Any) -> str:
    url = _required(env, key, default)
    for scheme in ("postgresql://", "postgres://"):
        if url.startswith(scheme):
            return url.replace(scheme, "postgresql+psycopg://", 1)
    return url


def _text(env: Mapping[str, str], key: str, default: str | None) -> str | None:
    return env.get(key, "").strip() or default


def _memory_model(env: Mapping[str, str], key: str, default: str) -> str | None:
    return _text(env, key, None) or _text(env, "OPENAI_EFFICIENCY_MODEL", default)


def _number(env: Mapping[str, str], key: str, default: int | float | None) -> int | float | None:
    raw = env.get(key, "")
    if not raw or (default is None and not raw.strip()):
        return default
    try:
        return float(raw) if isinstance(default, float) else int(raw)
    except ValueError as exc:
        expected = "a float" if isinstance(default, float) else "an integer"
        raise ConfigurationError(f"{key} must be {expected}.") from exc


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{key} must be a boolean (true/false).")


def _csv(env: Mapping[str, str], key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    return tuple(part.strip() for part in env.get(key, "").split(",") if part.strip())


def _token_budgets(env: Mapping[str, str], key: str, default: Any) -> tuple[tuple[str, int], ...]:
    try:
        return tuple((model.strip(), int(limit)) for model, _, limit in (part.partition("=") for part in _csv(env, key)))
    except ValueError as exc:
        raise ConfigurationError(f"{key} must contain model=positive-integer pairs.") from exc


def _int_csv(env: Mapping[str, str], key: str, default: Any) -> tuple[int, ...]:
    try:
        return tuple(dict.fromkeys(map(int, _csv(env, key))))
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a comma-separated list of integers.") from exc


def _invocation_modes(env: Mapping[str, str], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(mode.lower().replace("-", "_") for mode in _csv(env, key) or default)


_PARSERS: dict[type, Parser] = {bool: _bool, int: _number, float: _number, str: _text, type(None): _text}


def _env(default: Any = MISSING, *, parse: Parser | None = None, key: str | None = None,
         bounds: tuple[int, int] | None = None, clamp: bool = False, choices: tuple[str, ...] = ()) -> Any:
    """Declare how one setting is read from the environment and validated."""
    metadata = {"parse": parse, "key": key, "bounds": bounds, "clamp": clamp, "choices": choices}
    return field(default=default, metadata=metadata)


@dataclass(slots=True, repr=False)
class Settings:
    discord_token: str = _env(parse=_required)
    openai_api_key: str = _env(parse=_required)
    database_url: str = _env(parse=_database_url)
    openai_base_url: str | None = None
    openai_fallback_api_key: str | None = None
    openai_fallback_base_url: str | None = None
    openai_fallback_chat_model: str | None = None
    openai_embedding_api_key: str | None = None
    openai_embedding_base_url: str | None = None
    twelve_data_api_key: str | None = None
    twelve_data_base_url: str = "https://api.twelvedata.com"
    tavily_api_key: str | None = None
    tavily_search_depth: str = _env("basic", choices=("ultra-fast", "fast", "basic", "advanced"))
    discord_guild_id: int | None = _env(None, parse=_number)
    discord_admin_user_id: int | None = _env(None, parse=_number)
    error_debug_channel_id: int | None = _env(None, parse=_number)
    discord_invocation_modes: tuple[str, ...] = _env((InvocationMode.MENTION_REPLY.value,), parse=_invocation_modes)
    discord_invocation_name: str = "Nycti"
    discord_ambient_channel_ids: tuple[int, ...] = _env((), parse=_int_csv)
    discord_ambient_cooldown_seconds: int = _env(30, bounds=(1, 3600))
    persist_bad_bot_diagnostics: bool = False
    emoji_auto_import_limit: int = _env(20, bounds=(0, 20))
    emoji_learning_enabled: bool = True
    openai_chat_model: str = "gpt-4.1-mini"
    openai_quick_model: str | None = None
    openai_deep_model: str | None = None
    openai_chat_model_fallbacks: tuple[str, ...] = _env((), parse=_csv)
    openai_daily_token_budgets: tuple[tuple[str, int], ...] = _env((), parse=_token_budgets)
    openai_daily_token_fallback_model: str | None = None
    openai_daily_token_fallback_reasoning_effort: str | None = _env(None, choices=REASONING_EFFORTS)
    openai_memory_model: str = _env("gpt-4.1-nano", parse=_memory_model)
    openai_reasoning_effort: str | None = _env(None, choices=REASONING_EFFORTS)
    openai_efficiency_reasoning_effort: str | None = _env(None, choices=REASONING_EFFORTS)
    openai_service_tier: str | None = _env(None, choices=("default", "fast", "priority"))
    openai_vision_model: str | None = None
    openai_embedding_model: str | None = None
    memory_confidence_threshold: float = 0.78
    channel_context_limit: int = _env(12, bounds=(3, 20))
    memory_retrieval_limit: int = _env(6, bounds=(1, 12))
    memory_confidence_half_life_days: int = _env(365, bounds=(30, 3650))
    memory_consolidation_min_memories: int = _env(6, bounds=(3, 50))
    memory_consolidation_cooldown_seconds: int = _env(21600, bounds=(3600, 604800))
    memory_user_snapshot_max_chars: int = _env(2400, bounds=(600, 8000))
    memory_guild_snapshot_max_chars: int = _env(2200, bounds=(600, 8000))
    memory_retention_never_retrieved_days: int = _env(180, bounds=(30, 3650))
    memory_retention_stale_retrieved_days: int = 365
    procedural_memory_enabled: bool = True
    max_completion_tokens: int = _env(700, bounds=(64, 8192), clamp=True)
    reminder_poll_seconds: int = _env(60, bounds=(30, 300))
    browser_tool_enabled: bool = False
    browser_tool_timeout_seconds: float = _env(20.0, bounds=(5, 120))
    browser_tool_headless: bool = True
    browser_tool_allow_headed: bool = False
    python_tool_enabled: bool = True
    python_tool_timeout_seconds: float = _env(3.0, bounds=(1, 10))
    python_tool_max_output_chars: int = _env(4000, bounds=(500, 12000))
    youtube_transcript_enabled: bool = True
    youtube_transcript_timeout_seconds: float = _env(10.0, bounds=(3, 30))
    youtube_transcript_max_chars: int = _env(6000, bounds=(1000, 20000))
    database_pool_size: int = _env(2, bounds=(1, 20))
    database_max_overflow: int = _env(13, bounds=(0, 30))
    resource_profile_interval_seconds: int = 300
    io_max_workers: int = _env(0, bounds=(0, 32))
    sqlite_backup: BackupConfig | None = _env(None, parse=lambda env, key, default: BackupConfig.from_env(env))
    maintenance_mode: bool = _env(False, key="NYCTI_MAINTENANCE_MODE")
    anthropic_api_key: str = ""
    anthropic_credit_usd: int = _env(0, key="ANTHROPIC_CREDIT")
    anthropic_chat_profile: str = ""

    def __post_init__(self) -> None:
        if self.anthropic_chat_profile not in ("", "opus-medium", "fable-low-fast"):
            raise ConfigurationError("Invalid ANTHROPIC_CHAT_PROFILE")
        if self.anthropic_chat_profile and (not self.anthropic_api_key or self.anthropic_credit_usd <= 0):
            raise ConfigurationError("Claude requires ANTHROPIC_API_KEY and positive ANTHROPIC_CREDIT")
        if self.sqlite_backup is not None:
            from sqlalchemy.engine import make_url

            backup_url = make_url(self.database_url)
            if backup_url.get_backend_name() != "sqlite" or backup_url.database in (None, "", ":memory:"):
                raise ConfigurationError("SQLITE_BACKUP_ENABLED requires a file-backed SQLite DATABASE_URL.")
        interval = self.resource_profile_interval_seconds
        if not _is_int(interval) or (interval != 0 and not 60 <= interval <= 3600):
            raise ConfigurationError("RESOURCE_PROFILE_INTERVAL_SECONDS must be 0 or between 60 and 3600.")
        for option in fields(self):
            value, key = getattr(self, option.name), option.name.upper()
            if bounds := option.metadata.get("bounds"):
                minimum, maximum = bounds
                if type(value) is bool or (type(option.default) is int and not isinstance(value, int)) \
                        or not minimum <= value <= maximum:
                    raise ConfigurationError(f"{key} must be between {minimum} and {maximum}.")
            choices = option.metadata.get("choices")
            if choices and value not in choices and not (value is None and option.default is None):
                raise ConfigurationError(f"{key} must be one of: {', '.join(choices)}.")
        fallback_values = (self.openai_fallback_api_key, self.openai_fallback_base_url, self.openai_fallback_chat_model)
        if any(fallback_values) and not all(fallback_values):
            raise ConfigurationError(
                "OPENAI_FALLBACK_API_KEY, OPENAI_FALLBACK_BASE_URL, and "
                "OPENAI_FALLBACK_CHAT_MODEL must be configured together."
            )
        if self.memory_confidence_threshold <= 0 or self.memory_confidence_threshold > 1:
            raise ConfigurationError("MEMORY_CONFIDENCE_THRESHOLD must be between 0 and 1.")
        if not self.memory_retention_never_retrieved_days <= self.memory_retention_stale_retrieved_days <= 3650:
            raise ConfigurationError(
                "MEMORY_RETENTION_STALE_RETRIEVED_DAYS must be between MEMORY_RETENTION_NEVER_RETRIEVED_DAYS and 3650."
            )
        self._validate_token_budgets()
        self._validate_invocation()
        if not self.database_url.startswith(DATABASE_PREFIXES):
            raise ConfigurationError(
                "DATABASE_URL must start with postgresql+psycopg://, postgresql://, postgres://, or sqlite:///."
            )

    def _validate_token_budgets(self) -> None:
        if not self.openai_daily_token_budgets:
            return
        budgeted_models: set[str] = set()
        for model, limit in self.openai_daily_token_budgets:
            if not model.strip() or not _is_int(limit) or limit <= 0:
                raise ConfigurationError("OPENAI_DAILY_TOKEN_BUDGETS must contain model=positive-integer pairs.")
            if model in budgeted_models:
                raise ConfigurationError(f"OPENAI_DAILY_TOKEN_BUDGETS contains duplicate model {model!r}.")
            budgeted_models.add(model)
        if not self.openai_daily_token_fallback_model:
            raise ConfigurationError(
                "OPENAI_DAILY_TOKEN_FALLBACK_MODEL is required when OPENAI_DAILY_TOKEN_BUDGETS is configured."
            )
        if self.openai_daily_token_fallback_model in budgeted_models:
            raise ConfigurationError("OPENAI_DAILY_TOKEN_FALLBACK_MODEL must not also have a daily token budget.")
        if self.openai_daily_token_fallback_reasoning_effort is None:
            self.openai_daily_token_fallback_reasoning_effort = "high"

    def _validate_invocation(self) -> None:
        supported = {mode.value for mode in InvocationMode}
        configured = set(self.discord_invocation_modes)
        if not configured or configured - supported:
            raise ConfigurationError(f"DISCORD_INVOCATION_MODES must contain only: {', '.join(sorted(supported))}.")
        if not self.discord_invocation_name.strip() or len(self.discord_invocation_name) > 64:
            raise ConfigurationError("DISCORD_INVOCATION_NAME must be between 1 and 64 characters.")
        if InvocationMode.AMBIENT.value in configured and not self.discord_ambient_channel_ids:
            raise ConfigurationError("DISCORD_AMBIENT_CHANNEL_IDS is required when ambient invocation is enabled.")
        if any(not _is_int(channel_id) or channel_id <= 0 for channel_id in self.discord_ambient_channel_ids):
            raise ConfigurationError("DISCORD_AMBIENT_CHANNEL_IDS values must be positive integers.")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        _load_dotenv()
        source = os.environ if env is None else env
        values: dict[str, Any] = {}
        for option in fields(cls):
            meta, default = option.metadata, option.default
            key = meta.get("key") or option.name.upper()
            parse = meta.get("parse") or _PARSERS.get(type(default))
            if parse is None:
                raise TypeError(f"Missing environment parser for {option.name}")
            value = parse(source, key, default)
            if meta.get("choices") and isinstance(value, str):
                value = value.lower()
            if meta.get("clamp"):
                lower, upper = meta["bounds"]
                if not lower <= value <= upper:
                    clamped = min(upper, max(lower, value))
                    LOGGER.warning("%s=%s outside supported bounds; using %s.", key, value, clamped)
                    value = clamped
            values[option.name] = value
        return cls(**values)
