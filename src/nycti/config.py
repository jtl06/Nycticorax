from __future__ import annotations

import logging
import os
from configparser import ConfigParser
from dataclasses import MISSING, Field, dataclass, field, fields
from typing import Any, Callable, Mapping

from dotenv import load_dotenv as _load_dotenv

from nycti.discord.invocation import InvocationMode

LOGGER = logging.getLogger(__name__)
REASONING_EFFORTS = ("high", "low", "medium", "minimal")
DATABASE_PREFIXES = ("sqlite+aiosqlite:///", "sqlite:///")
_BUDGET_ERROR = "OPENAI_DAILY_TOKEN_BUDGETS must contain model=positive-integer pairs."


class ConfigurationError(ValueError):
    pass


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _csv(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _token_budgets(raw: str) -> tuple[tuple[str, int], ...]:
    try:
        return tuple((model.strip(), int(limit)) for model, _, limit in (part.partition("=") for part in _csv(raw)))
    except ValueError as exc:
        raise ConfigurationError(_BUDGET_ERROR) from exc


def _env(default: Any, *, parse: Callable[[str], Any] | None = None, key: str | None = None, fallback: str | None = None,
         bounds: tuple[int, int] | None = None, clamp: bool = False, choices: tuple[str, ...] = ()) -> Any:
    """Declare how one setting is read from the environment and validated."""
    return field(default=default, metadata=dict(parse=parse, key=key, fallback=fallback,
                                                bounds=bounds, clamp=clamp, choices=choices))


def _read(option: Field[Any], source: Mapping[str, str]) -> Any:
    meta, default = option.metadata, option.default
    key = meta.get("key") or option.name.upper()
    parse = meta.get("parse") or (str if default is MISSING or default is None else type(default))
    raw = source.get(key, "")
    # Only text and optional IDs treat whitespace alone as absent.
    if parse is str:
        raw = raw.strip()
    if not raw and (fallback := meta.get("fallback")):
        raw = source.get(fallback, "").strip()
    if not raw or (default is None and not raw.strip()):
        if default is MISSING:
            raise ConfigurationError(f"Missing required environment variable: {key}")
        return default
    if parse is str:
        return raw.lower() if meta.get("choices") else raw
    if parse is bool:
        flag = ConfigParser.BOOLEAN_STATES.get(raw.strip().lower())
        if flag is None:
            raise ConfigurationError(f"{key} must be a boolean (true/false).")
        return flag
    if parse not in (int, float):
        return parse(raw) or default
    try:
        value = parse(raw)
    except ValueError as exc:
        expected = "a float" if parse is float else "an integer"
        raise ConfigurationError(f"{key} must be {expected}.") from exc
    if meta.get("clamp"):
        lower, upper = meta["bounds"]
        if not lower <= value <= upper:
            clamped = min(upper, max(lower, value))
            LOGGER.warning("%s=%s outside supported bounds; using %s.", key, value, clamped)
            return clamped
    return value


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
    exa_api_key: str | None = None
    tavily_api_key: str | None = None
    tavily_search_depth: str = _env("basic", choices=("ultra-fast", "fast", "basic", "advanced"))
    discord_guild_id: int | None = _env(None, parse=int)
    discord_admin_user_id: int | None = _env(None, parse=int)
    error_debug_channel_id: int | None = _env(None, parse=int)
    discord_invocation_modes: tuple[str, ...] = _env(
        (InvocationMode.MENTION_REPLY.value,), parse=lambda raw: _csv(raw.lower().replace("-", "_"))
    )
    discord_invocation_name: str = "Nycti"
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
    openai_memory_model: str = _env("gpt-4.1-nano", fallback="OPENAI_EFFICIENCY_MODEL")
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
    procedural_memory_enabled: bool = False
    max_completion_tokens: int = _env(700, bounds=(64, 8192), clamp=True)
    reminder_poll_seconds: int = _env(60, bounds=(30, 300))
    python_tool_enabled: bool = True
    python_tool_timeout_seconds: float = _env(3.0, bounds=(1, 10))
    python_tool_max_output_chars: int = _env(4000, bounds=(500, 12000))
    youtube_transcript_enabled: bool = True
    youtube_transcript_timeout_seconds: float = _env(10.0, bounds=(3, 30))
    youtube_transcript_max_chars: int = _env(6000, bounds=(1000, 20000))
    resource_profile_interval_seconds: int = 300
    io_max_workers: int = _env(0, bounds=(0, 32))
    maintenance_mode: bool = _env(False, key="NYCTI_MAINTENANCE_MODE")
    anthropic_api_key: str = ""
    anthropic_credit_usd: int = _env(0, key="ANTHROPIC_CREDIT")
    anthropic_spend_cap_usd: int | None = _env(None, parse=int)
    anthropic_chat_profile: str = ""
    anthropic_memory_profile: str = _env("", choices=("", "sonnet-5-6-medium"))

    @property
    def memory_model(self) -> str:
        """Configured writer for diagnostics, independent of the OpenAI fallback."""
        if self.anthropic_memory_profile:
            from nycti.llm.claude_chat import PROFILES

            return PROFILES[self.anthropic_memory_profile].model
        return self.openai_memory_model

    def __post_init__(self) -> None:
        if self.anthropic_chat_profile not in (
            "", "opus-5-6-medium", "opus-medium", "sonnet-medium", "fable-low-fast", "fable-low-standard",
        ):
            raise ConfigurationError("Invalid ANTHROPIC_CHAT_PROFILE")
        if (self.anthropic_chat_profile or self.anthropic_memory_profile) and (
            not self.anthropic_api_key or self.anthropic_credit_usd <= 0
        ):
            raise ConfigurationError("Claude requires ANTHROPIC_API_KEY and positive ANTHROPIC_CREDIT")
        cap = self.anthropic_spend_cap_usd
        if cap is not None and (not _is_int(cap) or cap < 0):
            raise ConfigurationError("ANTHROPIC_SPEND_CAP_USD must be a nonnegative whole dollar amount.")
        interval = self.resource_profile_interval_seconds
        if not _is_int(interval) or (interval != 0 and not 60 <= interval <= 3600):
            raise ConfigurationError("RESOURCE_PROFILE_INTERVAL_SECONDS must be 0 or between 60 and 3600.")
        for option in fields(self):
            value, key = getattr(self, option.name), option.name.upper()
            if bounds := option.metadata.get("bounds"):
                minimum, maximum = bounds
                wrong_type = not _is_int(value) if type(option.default) is int else type(value) is bool
                if wrong_type or not minimum <= value <= maximum:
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
        if not any(self.database_url.startswith(p) and self.database_url[len(p):].split("?", 1)[0].strip()
                   for p in DATABASE_PREFIXES):
            raise ConfigurationError("DATABASE_URL must specify a SQLite file or :memory: using sqlite:/// or sqlite+aiosqlite:///.")

    def _validate_token_budgets(self) -> None:
        if not self.openai_daily_token_budgets:
            return
        budgeted_models: set[str] = set()
        for model, limit in self.openai_daily_token_budgets:
            if not model.strip() or not _is_int(limit) or limit <= 0:
                raise ConfigurationError(_BUDGET_ERROR)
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

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None, *, overrides: Mapping[str, str] | None = None,
    ) -> Settings:
        """Only implicit startup configuration may read the local .env file."""
        if env is None:
            _load_dotenv()
            env = os.environ
        source = {**env, **overrides} if overrides else env
        return cls(**{option.name: _read(option, source) for option in fields(cls)})
