from __future__ import annotations

import json
import re
from typing import Mapping

_STRUCTURED_OUTPUT_REQUEST_RE = re.compile(
    r"\b(?:json|jsonl|machine[- ]readable|structured\s+(?:data|output|response))\b",
    re.IGNORECASE,
)
_ANSWER_FIELDS = ("answer", "response", "reply", "text", "summary", "read", "analysis")
_QUALIFIER_FIELDS = ("caveat", "note", "warning")


def normalize_discord_answer(answer: str, *, request_text: str = "") -> str:
    """Unwrap accidental JSON answer envelopes while preserving requested JSON."""
    if _STRUCTURED_OUTPUT_REQUEST_RE.search(request_text):
        return answer
    payload = _parse_complete_json_object(answer)
    if payload is None:
        return answer
    texts = {key: value.strip() for key, value in payload.items() if isinstance(value, str) and value.strip()}
    primary_key = next((key for key in _ANSWER_FIELDS if key in texts), None)
    if primary_key is None:
        return answer
    details: list[str] = []
    excluded = {primary_key, *_QUALIFIER_FIELDS}
    if "as_of" in texts:
        details.append(f"As of {texts['as_of']}.")
        excluded.add("as_of")
    for key, value in payload.items():
        if key not in excluded and value is not None and (rendered := _render_value(value)):
            details.append(f"{key.replace('_', ' ').strip().capitalize()}: {rendered}")
    sections = [texts[primary_key], "\n".join(details), *(texts[k] for k in _QUALIFIER_FIELDS if k in texts)]
    return "\n\n".join(dict.fromkeys(section for section in sections if section))


def _parse_complete_json_object(text: str) -> Mapping[str, object] | None:
    candidate = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", candidate, re.IGNORECASE)
    if fence is not None:
        candidate = fence.group(1).strip()
    if not candidate.startswith("{") or not candidate.endswith("}"):
        return None
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _render_value(value: object) -> str:
    if isinstance(value, Mapping):
        return "; ".join(
            f"{str(key).replace('_', ' ')} {rendered}" for key, item in value.items() if (rendered := _render_value(item))
        )
    if isinstance(value, list):
        return ", ".join(rendered for item in value if (rendered := _render_value(item)))
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (str, int, float)):
        return str(value).strip()
    return ""
