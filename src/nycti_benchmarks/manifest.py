from __future__ import annotations

from dataclasses import fields, replace
import math
from pathlib import Path
import re
from typing import Any, Mapping

from nycti.chat.tool_io import ToolStatus
from nycti.chat.tools.registry import TOOL_SPECS
from nycti.chat.tools.stock_workflows import normalized_symbols
from nycti.market_models import finite_number
from nycti.yahoo.models import YahooMarketSnapshot
from nycti_benchmarks.contracts import (
    LIVE_BENCHMARK_IMAGE_MIME_TYPES,
    LiveBenchmarkCase,
    LiveBenchmarkChecks,
    LiveBenchmarkDiscordContext,
    LiveBenchmarkDiscordMessage,
    LiveBenchmarkManifest,
    LiveBenchmarkMode,
    LiveBenchmarkPromptContext,
    LiveBenchmarkToolFixture,
    MAX_LIVE_BENCHMARK_CONTEXT_CHARS,
    MAX_LIVE_BENCHMARK_DISCORD_AGE_MINUTES,
    MAX_LIVE_BENCHMARK_DISCORD_MESSAGES,
    MAX_LIVE_BENCHMARK_DISCORD_MESSAGE_CHARS,
    MAX_LIVE_BENCHMARK_PROMPT_CHARS,
)
from nycti_benchmarks.regex import json_object, optional_bool, parse_regex_groups, parse_regex_list


# Public inputs are explicit. Internal fields such as report receipts must never be supplied by a fixture.
_ROOT_KEYS = {"version", "description", "mode_defaults", "cases"}
_CASE_KEYS = {
    "id", "mode", "prompt", "description", "context", "discord", "image_fixture",
    "tool_fixtures", "scenario_id", "scenario_turn", "scenario_reply_turn", "scenario_minute", "checks",
}
_CONTEXT_KEYS = ("personal_profile", "memories", "memory_snapshot", "market_watchlist")
_DISCORD_CONTEXT_KEYS = {"recent_messages", "reply_chain", "requester"}
_DISCORD_MESSAGE_KEYS = {"author", "content", "minutes_ago"}
_TOOL_FIXTURE_KEYS = {"tool", "arguments", "content", "status", "provenance", "market_snapshot"}
_TOOL_CHECK_KEYS = ("required_tools", "required_attempted_tools", "required_any_tools", "forbidden_tools")
_REGEX_CHECK_KEYS = ("answer_regex", "forbidden_answer_regex")
_BOOL_CHECK_KEYS = ("grounding_required", "image_delivery_required")
_CHECK_KEYS = {
    *_TOOL_CHECK_KEYS, *_REGEX_CHECK_KEYS, *_BOOL_CHECK_KEYS, "answer_regex_groups", "required_document",
    "metric_min", "metric_max", "metric_equals", "max_answer_chars", "max_tool_calls",
    "report_prices", "report_returns", "ranked_caps_usd_b",
}
_MODE_DEFAULT_KEYS = {"fixtures", "canaries"}
# Mode defaults may set only SLO metric maps, merged key-wise beneath each case's own values.
_MODE_DEFAULT_CHECK_KEYS = ("metric_max", "metric_equals")
# Recent messages run oldest to newest; the reply chain runs from the nearest reply outward.
_DISCORD_THREADS = {
    "recent_messages": (True, "oldest to newest"),
    "reply_chain": (False, "nearest reply first"),
}
_CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def parse_live_benchmark_manifest(raw: object) -> LiveBenchmarkManifest:
    root = json_object(raw, "Live benchmark manifest", _ROOT_KEYS)
    version = root.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("Live benchmark manifest version must be a positive integer")
    description = _optional_string(root, "description")
    raw_cases = root.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("Live benchmark manifest cases must be a non-empty array")

    mode_defaults = _parse_mode_defaults(root.get("mode_defaults", {}))
    cases = tuple(
        _parse_case(value, index=index, mode_defaults=mode_defaults)
        for index, value in enumerate(raw_cases)
    )
    seen: set[str] = set()
    for case in cases:
        if case.case_id in seen:
            raise ValueError(f"Duplicate live benchmark case id: {case.case_id}")
        seen.add(case.case_id)
    _validate_scenario_order(cases)
    return LiveBenchmarkManifest(
        version=version,
        description=description,
        cases=cases,
        mode_defaults=mode_defaults,
    )


def _parse_case(
    value: object,
    *,
    index: int,
    mode_defaults: Mapping[LiveBenchmarkMode, LiveBenchmarkChecks],
) -> LiveBenchmarkCase:
    index_label = f"Live benchmark case at index {index}"
    raw = json_object(value, index_label, _CASE_KEYS)
    case_id = _required_string(raw, "id", index_label)
    if _CASE_ID_RE.fullmatch(case_id) is None:
        raise ValueError(
            f"{index_label} id must use 1-64 lowercase letters, numbers, hyphens, or underscores"
        )
    label = f"Live benchmark case {case_id}"
    prompt = _required_string(raw, "prompt", label)
    if len(prompt) > MAX_LIVE_BENCHMARK_PROMPT_CHARS:
        raise ValueError(
            f"{label} prompt is {len(prompt)} characters; "
            f"maximum is {MAX_LIVE_BENCHMARK_PROMPT_CHARS}"
        )
    if prompt != prompt.strip():
        raise ValueError(f"{label} prompt must not have outer whitespace")
    raw_mode = _required_string(raw, "mode", label)
    try:
        mode = LiveBenchmarkMode(raw_mode)
    except ValueError as exc:
        raise ValueError(f"{label} mode must be fixtures or canaries") from exc
    if mode == LiveBenchmarkMode.ALL:
        raise ValueError(f"{label} cannot use mode all")
    checks = _merge_mode_default_checks(
        mode_defaults.get(mode),
        _parse_checks(raw.get("checks"), case_id=case_id),
    )
    context = _parse_prompt_context(raw.get("context"), label=f"{label} context")
    discord_context = _parse_discord_context(raw.get("discord"), label=f"{label} discord")
    if mode is not LiveBenchmarkMode.FIXTURES and not (context.is_empty and discord_context.is_empty):
        raise ValueError(f"{label} context is allowed only for fixture cases")
    image_fixture = _optional_string(raw, "image_fixture")
    if image_fixture:
        image_path = Path(image_fixture)
        if (
            image_path.is_absolute()
            or ".." in image_path.parts
            or image_path.suffix.casefold() not in LIVE_BENCHMARK_IMAGE_MIME_TYPES
        ):
            raise ValueError(f"{label} image_fixture must be a relative JPEG, PNG, or WebP path")
    return LiveBenchmarkCase(
        case_id=case_id,
        mode=mode,
        prompt=prompt,
        checks=checks,
        description=_optional_string(raw, "description"),
        context=context,
        discord=discord_context,
        image_fixture=image_fixture,
        tool_fixtures=_parse_tool_fixtures(raw.get("tool_fixtures"), label=label),
        scenario_id=_optional_string(raw, "scenario_id"),
        scenario_turn=_optional_int(raw, "scenario_turn", label=label, minimum=0) or 0,
        scenario_reply_turn=_optional_int(raw, "scenario_reply_turn", label=label, minimum=0) or 0,
        scenario_minute=_optional_int(raw, "scenario_minute", label=label, minimum=0),
    )


def parse_market_snapshot(raw: object) -> YahooMarketSnapshot:
    if not isinstance(raw, dict) or set(raw).difference(field.name for field in fields(YahooMarketSnapshot)):
        raise ValueError("market_snapshot must contain YahooMarketSnapshot fields only")
    if not isinstance(raw.get("symbol"), str) or not raw["symbol"].strip():
        raise ValueError("market_snapshot requires a symbol")
    text_fields = {"symbol", "currency", "exchange_name", "timezone_name", "market_state", "extended_session"}
    for key, value in raw.items():
        if value is None:
            continue
        if key in text_fields:
            if not isinstance(value, str):
                raise ValueError("market_snapshot text fields must be strings")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("market_snapshot numeric fields must be finite numbers")
    return YahooMarketSnapshot(**raw)


def _parse_tool_fixtures(value: object | None, *, label: str) -> tuple[LiveBenchmarkToolFixture, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 24:
        raise ValueError(f"{label} tool_fixtures must contain at most 24 items")
    fixtures = []
    for index, item in enumerate(value):
        fixture_label = f"{label} tool fixture {index}"
        raw = json_object(item, fixture_label, _TOOL_FIXTURE_KEYS)
        tool = _required_string(raw, "tool", fixture_label)
        if tool not in TOOL_SPECS:
            raise ValueError(f"{fixture_label} references unknown tool {tool!r}")
        arguments = raw.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ValueError(f"{fixture_label} arguments must be an object")
        content = _bounded_text(
            _required_string(raw, "content", fixture_label), 16_000, f"{fixture_label} content"
        )
        try:
            status = ToolStatus(str(raw.get("status", "ok")))
        except ValueError as exc:
            raise ValueError(f"{fixture_label} status must be ok, empty, or error") from exc
        fixtures.append(
            LiveBenchmarkToolFixture(
                tool=tool,
                arguments=arguments,
                content=content,
                status=status,
                provenance=_string_tuple(raw.get("provenance", []), label=f"{fixture_label} provenance"),
                market_snapshot=(
                    parse_market_snapshot(raw["market_snapshot"]) if "market_snapshot" in raw else None
                ),
            )
        )
    return tuple(fixtures)


def _validate_scenario_order(cases: tuple[LiveBenchmarkCase, ...]) -> None:
    clocks: dict[str, int | None] = {}
    expected: dict[str, int] = {}
    for case in cases:
        minute = case.scenario_minute
        previous = clocks.get(case.scenario_id)
        if minute is not None and case.context.memory_snapshot:
            raise ValueError("Timed scenarios read snapshots from synthetic SQLite; seed memories instead")
        if minute is not None and (
            not case.scenario_id or minute > MAX_LIVE_BENCHMARK_DISCORD_AGE_MINUTES
            or (previous is not None and minute < previous)
        ):
            raise ValueError(f"Invalid scenario_minute for {case.case_id}")
        if case.scenario_id in clocks and (previous is None) != (minute is None):
            raise ValueError("All turns of a timed scenario must specify scenario_minute")
        clocks[case.scenario_id] = minute
        if case.scenario_reply_turn and (
            not case.scenario_id or case.scenario_reply_turn >= case.scenario_turn
        ):
            raise ValueError(f"Live benchmark case {case.case_id} must reply to an earlier scenario turn")
        if (case.scenario_id or case.tool_fixtures) and case.mode != "fixtures":
            raise ValueError(
                f"Live benchmark case {case.case_id} scenarios and tool_fixtures require fixtures mode"
            )
        if not case.scenario_id:
            if case.scenario_turn:
                raise ValueError(
                    f"Live benchmark case {case.case_id} has scenario_turn without scenario_id"
                )
            continue
        turn = expected.get(case.scenario_id, 1)
        if case.scenario_turn != turn:
            raise ValueError(
                f"Live benchmark scenario {case.scenario_id} expected turn {turn}, "
                f"got {case.scenario_turn}"
            )
        expected[case.scenario_id] = turn + 1


def _parse_prompt_context(value: object | None, *, label: str) -> LiveBenchmarkPromptContext:
    if value is None:
        return LiveBenchmarkPromptContext()
    raw = json_object(value, label, _CONTEXT_KEYS)
    return LiveBenchmarkPromptContext(
        **{
            key: _bounded_text(
                _optional_string(raw, key),
                MAX_LIVE_BENCHMARK_CONTEXT_CHARS,
                f"{label} {key}",
            )
            for key in _CONTEXT_KEYS
        }
    )


def _parse_discord_context(value: object | None, *, label: str) -> LiveBenchmarkDiscordContext:
    if value is None:
        return LiveBenchmarkDiscordContext()
    raw = json_object(value, label, _DISCORD_CONTEXT_KEYS)
    requester = _optional_string(raw, "requester") or "benchmark"
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", requester) is None or requester.casefold() == "nycti":
        raise ValueError(f"{label} requester must be a short synthetic actor label")
    threads = {
        name: _parse_discord_messages(raw.get(name, []), label=f"{label} {name}")
        for name in _DISCORD_THREADS
    }
    for name, (oldest_first, order) in _DISCORD_THREADS.items():
        ages = [message.minutes_ago for message in threads[name]]
        if ages != sorted(ages, reverse=oldest_first):
            raise ValueError(f"{label} {name} must be ordered {order}")
    if sum(map(len, threads.values())) > MAX_LIVE_BENCHMARK_DISCORD_MESSAGES:
        raise ValueError(
            f"{label} context exceeds {MAX_LIVE_BENCHMARK_DISCORD_MESSAGES} messages"
        )
    return LiveBenchmarkDiscordContext(
        recent_messages=threads["recent_messages"],
        reply_chain=threads["reply_chain"],
        requester=requester,
    )


def _parse_discord_messages(value: object, *, label: str) -> tuple[LiveBenchmarkDiscordMessage, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    messages = []
    for index, item in enumerate(value):
        message_label = f"{label} message {index}"
        raw = json_object(item, message_label, _DISCORD_MESSAGE_KEYS)
        author = _required_string(raw, "author", message_label)
        content = _required_string(raw, "content", message_label)
        minutes_ago = raw.get("minutes_ago")
        if (
            not isinstance(minutes_ago, int)
            or isinstance(minutes_ago, bool)
            or not 0 <= minutes_ago <= MAX_LIVE_BENCHMARK_DISCORD_AGE_MINUTES
        ):
            raise ValueError(
                f"{message_label} minutes_ago must be an integer between 0 and "
                f"{MAX_LIVE_BENCHMARK_DISCORD_AGE_MINUTES}"
            )
        if len(author) > 80:
            raise ValueError(f"{message_label} author must not exceed 80 characters")
        messages.append(
            LiveBenchmarkDiscordMessage(
                author=author,
                content=_bounded_text(
                    content, MAX_LIVE_BENCHMARK_DISCORD_MESSAGE_CHARS, f"{message_label} content"
                ),
                minutes_ago=minutes_ago,
            )
        )
    return tuple(messages)


def _parse_checks(value: object, *, case_id: str) -> LiveBenchmarkChecks:
    label = f"Live benchmark case {case_id}"
    raw = json_object(value, f"{label} checks", _CHECK_KEYS)
    values: dict[str, Any] = {
        key: _tool_names(raw, key, label=label, require_nonempty_if_present=key == "required_any_tools")
        for key in _TOOL_CHECK_KEYS
    }
    required = {
        name for key in _TOOL_CHECK_KEYS if key != "forbidden_tools" for name in values[key]
    }
    overlap = required.intersection(values["forbidden_tools"])
    if overlap:
        raise ValueError(f"{label} both requires and forbids tools: {sorted(overlap)}")
    values.update({key: optional_bool(raw, key, label) for key in _BOOL_CHECK_KEYS})
    if "report_prices" in raw and "report_returns" in raw:
        raise ValueError(f"{label} cannot require both a quote and a return receipt")
    for key in ("report_prices", "report_returns", "ranked_caps_usd_b"):
        if key not in raw:
            continue
        rows = raw[key]
        if (not isinstance(rows, dict) or not rows or normalized_symbols(list(rows)) != tuple(rows)
                or any(n is not None and (not finite_number(n) or (key != "report_returns" and n <= 0))
                       for n in rows.values())
                or (key == "ranked_caps_usd_b" and None in rows.values())):
            raise ValueError(f"{label} {key} has invalid symbols or values")
        values[key] = rows
    if "required_document" in raw:
        values["required_document"] = _required_string(raw, "required_document", label)
    values.update({key: parse_regex_list(raw, key, case_id=case_id) for key in _REGEX_CHECK_KEYS})
    values.update(
        answer_regex_groups=parse_regex_groups(raw, case_id=case_id),
        metric_min=_metric_map(raw, "metric_min", label=label, numeric=True),
        metric_max=_metric_map(raw, "metric_max", label=label, numeric=True),
        metric_equals=_metric_map(raw, "metric_equals", label=label, numeric=False),
        max_answer_chars=_optional_int(raw, "max_answer_chars", label=label, minimum=1),
        max_tool_calls=_optional_int(raw, "max_tool_calls", label=label, minimum=0),
    )
    return LiveBenchmarkChecks(**values)


def _parse_mode_defaults(value: object) -> dict[LiveBenchmarkMode, LiveBenchmarkChecks]:
    raw = json_object(value, "Live benchmark mode_defaults", _MODE_DEFAULT_KEYS)
    return {
        LiveBenchmarkMode(mode_name): _parse_checks(
            json_object(defaults, f"Live benchmark mode_defaults {mode_name}", _MODE_DEFAULT_CHECK_KEYS),
            case_id=f"mode-default-{mode_name}",
        )
        for mode_name, defaults in raw.items()
    }


def _merge_mode_default_checks(
    defaults: LiveBenchmarkChecks | None, case_checks: LiveBenchmarkChecks
) -> LiveBenchmarkChecks:
    if defaults is None:
        return case_checks
    return replace(
        case_checks,
        metric_max={**defaults.metric_max, **case_checks.metric_max},
        metric_equals={**defaults.metric_equals, **case_checks.metric_equals},
    )


def _required_string(value: Mapping[str, object], key: str, label: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item.strip():
        raise ValueError(f"{label} {key} must be a non-empty string")
    return item


def _optional_string(value: Mapping[str, object], key: str) -> str:
    item = value.get(key, "")
    if not isinstance(item, str):
        raise ValueError(f"{key} must be a string")
    return item.strip()


def _bounded_text(text: str, limit: int, label: str) -> str:
    if len(text) > limit:
        raise ValueError(f"{label} exceeds {limit} characters")
    return text


def _string_tuple(value: object, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a string array")
    return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))


def _tool_names(
    value: Mapping[str, object],
    key: str,
    *,
    label: str,
    require_nonempty_if_present: bool = False,
) -> tuple[str, ...]:
    item = value.get(key, [])
    if not isinstance(item, list) or not all(
        isinstance(name, str) and name for name in item
    ):
        raise ValueError(f"{label} {key} must be a string array")
    if key in value and require_nonempty_if_present and not item:
        raise ValueError(f"{label} {key} must not be empty")
    names = tuple(dict.fromkeys(item))
    unknown = sorted(set(names) - TOOL_SPECS.keys())
    if unknown:
        raise ValueError(f"{label} {key} has unknown tools: {unknown}")
    return names


def _metric_map(
    value: Mapping[str, object], key: str, *, label: str, numeric: bool
) -> dict[str, Any]:
    """Thresholds map to floats; ``metric_equals`` maps to exact strings or integers."""
    item = value.get(key, {})
    allowed: tuple[type, ...] = (int, float) if numeric else (int, str)
    if not isinstance(item, dict) or not all(
        isinstance(name, str)
        and name
        and isinstance(expected, allowed)
        and not isinstance(expected, bool)
        for name, expected in item.items()
    ):
        kind = "numbers" if numeric else "strings or integers"
        raise ValueError(f"{label} {key} must map metric names to {kind}")
    return {name: float(expected) if numeric else expected for name, expected in item.items()}


def _optional_int(
    value: Mapping[str, object], key: str, *, label: str, minimum: int
) -> int | None:
    if key not in value:
        return None
    item = value[key]
    if not isinstance(item, int) or isinstance(item, bool) or item < minimum:
        qualifier = "positive" if minimum == 1 else "non-negative"
        raise ValueError(f"{label} {key} must be a {qualifier} integer")
    return item
