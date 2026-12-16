from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True, slots=True)
class LiveBenchmarkRegexGroup:
    patterns: tuple[str, ...]
    minimum: int
    case_sensitive: bool = False


_REGEX_GROUP_KEYS = {"patterns", "minimum", "case_sensitive"}


def json_object(value: object, label: str, allowed: Collection[str]) -> dict[str, Any]:
    """Validate one manifest object: string keys, all of them allowed.

    This lives beneath ``contracts`` and ``manifest`` so regex groups and the
    manifest parser share one implementation without an import cycle.
    """
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if not all(isinstance(key, str) for key in value):
        raise ValueError(f"{label} keys must be strings")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValueError(f"{label} has unknown fields: {unknown}")
    return value


def optional_bool(value: Mapping[str, object], key: str, label: str) -> bool:
    item = value.get(key, False)
    if not isinstance(item, bool):
        raise ValueError(f"{label} {key} must be a boolean")
    return item


def parse_regex_list(
    value: Mapping[str, object],
    key: str,
    *,
    case_id: str,
) -> tuple[str, ...]:
    item = value.get(key, [])
    if not isinstance(item, list) or not all(
        isinstance(pattern, str) and pattern for pattern in item
    ):
        raise ValueError(f"Live benchmark case {case_id} {key} must be a string array")
    patterns = tuple(item)
    for pattern in patterns:
        if len(pattern) > 500:
            raise ValueError(
                f"Live benchmark case {case_id} {key} pattern exceeds 500 characters"
            )
        try:
            re.compile(pattern, re.IGNORECASE | re.DOTALL)
        except re.error as exc:
            raise ValueError(
                f"Live benchmark case {case_id} {key} has invalid regex {pattern!r}: {exc}"
            ) from exc
    return patterns


def parse_regex_groups(
    value: Mapping[str, object],
    *,
    case_id: str,
) -> tuple[LiveBenchmarkRegexGroup, ...]:
    item = value.get("answer_regex_groups", [])
    if not isinstance(item, list):
        raise ValueError(
            f"Live benchmark case {case_id} answer_regex_groups must be an array"
        )
    groups: list[LiveBenchmarkRegexGroup] = []
    for index, group_value in enumerate(item):
        label = f"Live benchmark case {case_id} answer_regex_groups[{index}]"
        raw = json_object(group_value, label, _REGEX_GROUP_KEYS)
        patterns = parse_regex_list(raw, "patterns", case_id=label)
        if not patterns:
            raise ValueError(f"{label} patterns must not be empty")
        if len(patterns) != len(set(patterns)):
            raise ValueError(f"{label} patterns must be unique")
        minimum = raw.get("minimum")
        if (
            not isinstance(minimum, int)
            or isinstance(minimum, bool)
            or not 1 <= minimum <= len(patterns)
        ):
            raise ValueError(
                f"{label} minimum must be between 1 and the number of patterns"
            )
        groups.append(
            LiveBenchmarkRegexGroup(
                patterns=patterns,
                minimum=minimum,
                case_sensitive=optional_bool(raw, "case_sensitive", label),
            )
        )
    return tuple(groups)
