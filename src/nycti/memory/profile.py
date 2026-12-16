from __future__ import annotations

import re

from nycti.memory.filtering import contains_sensitive_pattern


MENTION_MARKER_RE = re.compile(
    r"(?:\buser_id=\d+\b|<@!?\d+>|@[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
MAX_PROFILE_CHARS = 1_600


def _normalized_lines(text: str) -> list[str]:
    """Non-empty lines with internal whitespace collapsed."""
    return [line for line in (" ".join(raw.split()) for raw in text.splitlines()) if line]


def clean_profile_markdown(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("markdown"):
            cleaned = cleaned[8:].strip()
    return "\n".join(_normalized_lines(cleaned))[:MAX_PROFILE_CHARS]


def strip_noncaller_profile_lines(profile_md: str) -> str:
    return "\n".join(line for line in _normalized_lines(profile_md) if not MENTION_MARKER_RE.search(line))


def strip_sensitive_profile_lines(profile_md: str) -> str:
    return "\n".join(
        line for line in profile_md.splitlines() if line.strip() and not contains_sensitive_pattern(line)
    )
