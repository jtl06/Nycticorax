"""Shared case, execution and scoring records. No provider or Discord client is constructed here."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias

from nycti.chat.tool_io import ToolStatus
from nycti.yahoo.models import YahooMarketSnapshot
from nycti_benchmarks.diagnostics import extract_called_tools, extract_successful_tools
from nycti_benchmarks.regex import LiveBenchmarkRegexGroup

MAX_LIVE_BENCHMARK_PROMPT_CHARS = 120
MAX_LIVE_BENCHMARK_CONTEXT_CHARS = 2_000
MAX_LIVE_BENCHMARK_DISCORD_MESSAGES = 20
MAX_LIVE_BENCHMARK_DISCORD_MESSAGE_CHARS = 600
MAX_LIVE_BENCHMARK_DISCORD_AGE_MINUTES = 60 * 24 * 30
MAX_LIVE_BENCHMARK_REPEATS = 3
MAX_LIVE_BENCHMARK_IMAGE_BYTES = 5 * 1024 * 1024
# Packaged image fixtures: the manifest accepts these suffixes and the loader sends these MIME types.
LIVE_BENCHMARK_IMAGE_MIME_TYPES = {
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
LIVE_BENCHMARK_FIXTURE_NOW = datetime(2026, 7, 10, 15, 30, tzinfo=UTC)


class LiveBenchmarkMode(StrEnum):
    FIXTURES = "fixtures"
    CANARIES = "canaries"
    ALL = "all"


class LiveBenchmarkStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    ERROR = "error"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class LiveBenchmarkChecks:
    required_tools: tuple[str, ...] = ()
    required_attempted_tools: tuple[str, ...] = ()
    required_any_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    answer_regex: tuple[str, ...] = ()
    answer_regex_groups: tuple[LiveBenchmarkRegexGroup, ...] = ()
    forbidden_answer_regex: tuple[str, ...] = ()
    metric_min: Mapping[str, float] = field(default_factory=dict)
    metric_max: Mapping[str, float] = field(default_factory=dict)
    metric_equals: Mapping[str, int | str] = field(default_factory=dict)
    report_prices: Mapping[str, float | None] = field(default_factory=dict)
    report_returns: Mapping[str, float | None] = field(default_factory=dict)
    ranked_caps_usd_b: Mapping[str, float] = field(default_factory=dict)
    required_document: str = ""
    grounding_required: bool = False
    image_delivery_required: bool = False
    max_answer_chars: int | None = None
    max_tool_calls: int | None = None

    @property
    def required_capabilities(self) -> frozenset[str]:
        """Tools which must all be available before this case is meaningful."""
        return frozenset((*self.required_tools, *self.required_attempted_tools))


@dataclass(frozen=True, slots=True)
class LiveBenchmarkPromptContext:
    """Synthetic prompt context for fixture cases; never sourced from production data."""

    personal_profile: str = ""
    memories: str = ""
    memory_snapshot: str = ""
    market_watchlist: str = ""

    @property
    def is_empty(self) -> bool:
        return self == LiveBenchmarkPromptContext()


@dataclass(frozen=True, slots=True)
class LiveBenchmarkDiscordMessage:
    """One synthetic Discord message; manifests list recent messages oldest first."""

    author: str
    content: str
    minutes_ago: int
    report_receipts_json: str = ""


@dataclass(frozen=True, slots=True)
class LiveBenchmarkDiscordContext:
    """Synthetic channel state; reply_chain is ordered from nearest reply outward."""

    recent_messages: tuple[LiveBenchmarkDiscordMessage, ...] = ()
    reply_chain: tuple[LiveBenchmarkDiscordMessage, ...] = ()
    requester: str = "benchmark"

    @property
    def is_empty(self) -> bool:
        return self == LiveBenchmarkDiscordContext()


@dataclass(frozen=True, slots=True)
class LiveBenchmarkToolFixture:
    tool: str
    arguments: Mapping[str, object]
    content: str
    status: ToolStatus = ToolStatus.OK
    provenance: tuple[str, ...] = ()
    market_snapshot: YahooMarketSnapshot | None = None


@dataclass(frozen=True, slots=True)
class LiveBenchmarkCase:
    case_id: str
    mode: LiveBenchmarkMode
    prompt: str
    checks: LiveBenchmarkChecks
    description: str = ""
    context: LiveBenchmarkPromptContext = field(default_factory=LiveBenchmarkPromptContext)
    discord: LiveBenchmarkDiscordContext = field(default_factory=LiveBenchmarkDiscordContext)
    image_fixture: str = ""
    tool_fixtures: tuple[LiveBenchmarkToolFixture, ...] = ()
    scenario_id: str = ""
    scenario_turn: int = 0
    scenario_reply_turn: int = 0
    scenario_minute: int | None = None  # Elapsed time in a timed mock channel, not wall-clock time.
    scenario_repeat: int = 1  # Set by the runner, never accepted from fixture data.


@dataclass(frozen=True, slots=True)
class LiveBenchmarkManifest:
    version: int
    cases: tuple[LiveBenchmarkCase, ...]
    description: str = ""
    mode_defaults: Mapping[LiveBenchmarkMode, LiveBenchmarkChecks] = field(default_factory=dict)
    asset_root: Path | None = None

    def get_case(self, case_id: str) -> LiveBenchmarkCase:
        for case in self.cases:
            if case.case_id == case_id:
                return case
        raise KeyError(case_id)


@dataclass(frozen=True, slots=True)
class LiveBenchmarkExecution:
    """One real foreground-model result supplied by the runtime integration."""

    answer: str
    metrics: Mapping[str, int | str] = field(default_factory=dict)
    called_tools: tuple[str, ...] | None = None
    successful_tools: tuple[str, ...] | None = None
    error: str = ""
    channel_content: str | None = None  # Images have no text fallback in subsequent Discord turns.
    chart_pngs: tuple[bytes, ...] = field(default=(), repr=False, compare=False)

    @property
    def resolved_called_tools(self) -> tuple[str, ...]:
        if self.called_tools is not None:
            return self.called_tools
        return extract_called_tools(self.metrics)

    @property
    def resolved_successful_tools(self) -> tuple[str, ...]:
        if self.successful_tools is not None:
            return self.successful_tools
        return extract_successful_tools(self.metrics)


@dataclass(frozen=True, slots=True)
class LiveBenchmarkCheckResult:
    check_id: str
    passed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class LiveBenchmarkEvaluation:
    status: LiveBenchmarkStatus
    checks: tuple[LiveBenchmarkCheckResult, ...] = ()
    reason: str = ""

    @property
    def score(self) -> int:
        return sum(check.passed for check in self.checks)

    @property
    def max_score(self) -> int:
        return len(self.checks)

    @property
    def failed_checks(self) -> tuple[str, ...]:
        return tuple(
            f"{check.check_id}: {check.detail}"
            for check in self.checks
            if not check.passed
        )


@dataclass(frozen=True, slots=True)
class LiveBenchmarkAttempt:
    batch_id: str
    case: LiveBenchmarkCase
    attempt_index: int
    evaluation: LiveBenchmarkEvaluation
    started_at: datetime
    latency_ms: int
    execution: LiveBenchmarkExecution | None = None

    @property
    def status(self) -> LiveBenchmarkStatus:
        return self.evaluation.status

    @property
    def attempt_id(self) -> str:
        return f"{self.batch_id}:{self.case.case_id}:{self.attempt_index}"


@dataclass(frozen=True, slots=True)
class LiveBenchmarkSuiteResult:
    batch_id: str
    manifest_version: int
    mode: LiveBenchmarkMode
    attempts: tuple[LiveBenchmarkAttempt, ...]
    started_at: datetime
    latency_ms: int
    observer_errors: tuple[str, ...] = ()

    @property
    def evidence_mode(self) -> str:
        return next((str(a.execution.metrics["benchmark_evidence_mode"]) for a in self.attempts
                     if a.execution and "benchmark_evidence_mode" in a.execution.metrics), "cited")

    def count(self, status: LiveBenchmarkStatus | str) -> int:
        normalized = LiveBenchmarkStatus(status)
        return sum(attempt.status == normalized for attempt in self.attempts)

    @property
    def passed(self) -> bool:
        return self.count(LiveBenchmarkStatus.PASS) > 0 and all(
            attempt.status in {LiveBenchmarkStatus.PASS, LiveBenchmarkStatus.SKIP}
            for attempt in self.attempts
        )


@dataclass(frozen=True, slots=True)
class LiveBenchmarkAggregate:
    attempt_count: int
    skipped_count: int
    pass_count: int
    fail_count: int
    error_count: int
    pass_rate: float
    check_score: int
    check_max_score: int
    check_rate: float
    latency_avg_ms: int
    latency_p50_ms: int
    latency_p90_ms: int
    latency_max_ms: int
    reply_generation_avg_ms: int
    model_turns_avg: float
    tool_calls_avg: float
    tokens_avg: int


LiveBenchmarkExecutor: TypeAlias = Callable[
    [LiveBenchmarkCase], Awaitable[LiveBenchmarkExecution]
]
LiveBenchmarkObserver: TypeAlias = Callable[[LiveBenchmarkAttempt], Awaitable[None]]
AvailableToolResolver: TypeAlias = Collection[str] | Callable[
    [LiveBenchmarkCase], Collection[str] | None
]
