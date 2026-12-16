"""Decode structured model output before the receiving feature validates its fields."""
from __future__ import annotations

import json
from typing import Any


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous duplicate JSON field")
    return fields


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Non-JSON number: {value}")


def parse_json_object_payload(text: str, *, strict: bool = False) -> dict[str, Any] | None:
    """Action tools require a bare object. Read paths can also accept a fenced answer."""
    if not isinstance(text, str):
        return None
    try:
        try:
            payload = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
        except json.JSONDecodeError:
            if strict or "{" not in text or "}" not in text:
                return None
            return parse_json_object_payload(text[text.index("{"):text.rindex("}") + 1], strict=True)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def coerce_json_bool(value: object) -> bool | None:
    """Distinguish a negative judgment from an absent or malformed one."""
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return {"true": True, "false": False}.get(value.strip().lower())
    return None


def model_confidence(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        score = float(value)
    except (ValueError, OverflowError):
        return None
    return score if 0 <= score <= 1 else None
