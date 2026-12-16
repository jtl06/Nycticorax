"""Pure procedural-memory policy: candidate validation, eligibility, ranking and state transitions.

Nothing here opens sessions, issues queries, calls providers, or owns caches.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import hashlib
import re
from typing import TYPE_CHECKING

from nycti.timezones import as_utc
from nycti.llm.payloads import coerce_json_bool, model_confidence, parse_json_object_payload
from nycti.memory.filtering import contains_sensitive_pattern, lexical_similarity, tokenize

if TYPE_CHECKING:
    from nycti.db.models import ProcedureMemory

PROCEDURE_STATUS_CANDIDATE = "candidate"
# Only explicitly validated rows can influence replies. Legacy "active" rows stay stored but inert.
PROCEDURE_STATUS_VALIDATED = "validated"
PROCEDURE_STATUS_RETIRED = "retired"
PROCEDURE_STATUS_LEGACY_ACTIVE = "active"
LEARNABLE_STATUSES = (PROCEDURE_STATUS_CANDIDATE, PROCEDURE_STATUS_VALIDATED)
MAX_PROCEDURE_TASK_CHARS = 240
MAX_PROCEDURE_STEP_CHARS = 180
MAX_PROCEDURE_STEPS = 5
MAX_PROCEDURE_MATCH_TERMS = 12
MAX_PROCEDURE_MATCH_TERM_CHARS = 40
MAX_ACTIVE_PROCEDURES_PER_GUILD = 48
MIN_RUNTIME_MATCH_SCORE = 0.12
MIN_REINFORCEMENT_SCORE = 0.20
MIN_TOOL_OVERLAP = 0.5
CANDIDATE_RETENTION = timedelta(days=45)
RETIRED_RETENTION = timedelta(days=90)
VALIDATED_IDLE_RETIREMENT = timedelta(days=365)
_UNSAFE_DETAIL_RE = re.compile(r"https?://|<@!?\d+>|(?:[$€£¥]\s*\d)|\b\d+(?:\.\d+)?%\b", re.I)
_NORMALIZE_KEY_RE = re.compile(r"[^a-z0-9]+")
_GENERIC_PROCEDURE_TERMS = frozenset(
    "answer current data explain fetch information latest look request result results retrieve today using".split()
)


@dataclass(frozen=True, slots=True)
class ProcedureCandidate:
    task_pattern: str
    steps: tuple[str, ...]
    tool_names: tuple[str, ...]
    match_terms: tuple[str, ...]
    confidence: float


@dataclass(frozen=True, slots=True)
class ProcedureMatch:
    procedure_id: int
    task_pattern: str
    steps: tuple[str, ...]
    tool_names: tuple[str, ...]
    success_count: int
    failure_count: int
    confidence: float
    score: float
    match_terms: tuple[str, ...] = ()


def _metric_values(value: object) -> Iterable[object]:
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        return value
    return str(value or "").split(",")


def parse_procedure_ids(value: object) -> tuple[int, ...]:
    parsed: dict[int, None] = {}
    for raw in _metric_values(value):
        try:
            parsed_id = int(str(raw).strip())
        except ValueError:
            continue
        if parsed_id > 0:
            parsed[parsed_id] = None
    return tuple(parsed)


def parse_tool_names(value: object) -> tuple[str, ...]:
    if str(value or "").strip() == "(none)":
        return ()
    names = (str(raw).strip().casefold() for raw in _metric_values(value))
    return tuple(dict.fromkeys(name for name in names if name))


def parse_candidate(text: str, *, successful_tools: tuple[str, ...]) -> ProcedureCandidate | None:
    """Validate model output into a value-free candidate, rejecting anything run-specific or sensitive."""
    payload = parse_json_object_payload(text)
    if not payload or not coerce_json_bool(payload.get("should_store")):
        return None
    task_pattern = _clean_text(payload.get("task_pattern"), MAX_PROCEDURE_TASK_CHARS)
    raw_steps = payload.get("steps")
    raw_terms = payload.get("match_terms")
    if not task_pattern or not isinstance(raw_steps, list) or not isinstance(raw_terms, list):
        return None
    steps = tuple(
        step for value in raw_steps[:MAX_PROCEDURE_STEPS] if (step := _clean_text(value, MAX_PROCEDURE_STEP_CHARS))
    )
    match_terms = tuple(
        dict.fromkeys(
            term.casefold()
            for value in raw_terms[:MAX_PROCEDURE_MATCH_TERMS]
            if (term := _clean_text(value, MAX_PROCEDURE_MATCH_TERM_CHARS))
        )
    )
    combined = "\n".join((task_pattern, *steps, *match_terms))
    if (
        not steps
        or len(match_terms) < 2
        or contains_sensitive_pattern(combined)
        or _UNSAFE_DETAIL_RE.search(combined)
    ):
        return None
    confidence = model_confidence(payload.get("confidence", 0.6))
    if confidence is None:
        return None
    return ProcedureCandidate(
        task_pattern=task_pattern,
        steps=steps,
        tool_names=successful_tools,
        match_terms=match_terms,
        confidence=min(max(confidence, 0.4), 0.95),
    )


def _clean_text(value: object, limit: int) -> str:
    return " ".join(str(value or "").strip().split())[:limit].strip()


def task_key(candidate: ProcedureCandidate) -> str:
    normalized = _NORMALIZE_KEY_RE.sub(" ", candidate.task_pattern.casefold()).strip()
    source = f"{normalized}\0{','.join(sorted(candidate.tool_names))}"
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def relevance(query: str, procedure: ProcedureMemory | ProcedureMatch) -> float:
    query_tokens = set(tokenize(query)).difference(_GENERIC_PROCEDURE_TERMS)
    best = 0.0
    for text in (
        procedure.task_pattern,
        " ".join(procedure.match_terms or []),
        " ".join(procedure.steps or []),
    ):
        tokens = set(tokenize(text)).difference(_GENERIC_PROCEDURE_TERMS)
        if query_tokens and tokens:
            best = max(best, len(query_tokens & tokens) / ((len(query_tokens) * len(tokens)) ** 0.5))
    return best


def quality(procedure: ProcedureMemory | ProcedureMatch) -> float:
    successes = max(int(procedure.success_count or 0), 0)
    failures = max(int(procedure.failure_count or 0), 0)
    confidence = min(max(float(procedure.confidence or 0.0), 0.0), 1.0)
    return (successes + 1) / (successes + failures + 2) * 0.65 + confidence * 0.35


def tool_similarity(left: object, right: object) -> float:
    left_set, right_set = set(parse_tool_names(left)), set(parse_tool_names(right))
    if not left_set or not right_set:
        return 0.0
    return len(left_set & right_set) / len(left_set | right_set)


def rank_procedures(query: str, procedures: Iterable[ProcedureMatch], *, limit: int) -> list[ProcedureMatch]:
    """Rank validated snapshots by relevance, returning at most two above the runtime floor."""
    ranked: list[ProcedureMatch] = []
    for procedure in procedures:
        match_relevance = relevance(query, procedure)
        if match_relevance >= MIN_RUNTIME_MATCH_SCORE:
            ranked.append(replace(procedure, score=match_relevance * 0.88 + quality(procedure) * 0.12))
    ranked.sort(key=lambda match: match.score, reverse=True)
    return ranked[: max(1, min(limit, 2))]


def selected_reinforcement_target(
    rows: Iterable[ProcedureMemory], tools: Iterable[str]
) -> ProcedureMemory | None:
    """Return the first selected row whose tools mostly match the successful run."""
    tool_set = tuple(tools)
    return next((row for row in rows if tool_similarity(tool_set, row.tool_names) >= MIN_TOOL_OVERLAP), None)


def closest_for_request(
    rows: Iterable[ProcedureMemory], *, tools: Iterable[str], request_text: str
) -> ProcedureMemory | None:
    return _closest_learnable(
        rows, tools=tools, text_similarity=lambda row: relevance(request_text, row),
        min_text_similarity=0.05, min_score=MIN_REINFORCEMENT_SCORE,
    )


def closest_duplicate(rows: Iterable[ProcedureMemory], candidate: ProcedureCandidate) -> ProcedureMemory | None:
    return _closest_learnable(
        rows, tools=candidate.tool_names,
        text_similarity=lambda row: lexical_similarity(candidate.task_pattern, row.task_pattern, row.match_terms or []),
        min_text_similarity=0.25, min_score=0.35,
    )


def _closest_learnable(
    rows: Iterable[ProcedureMemory], *, tools: Iterable[str],
    text_similarity: Callable[[ProcedureMemory], float], min_text_similarity: float, min_score: float,
) -> ProcedureMemory | None:
    """Return the best row (callers pass only learnable statuses) sharing most tools and enough wording."""
    tool_set = tuple(tools)
    best: tuple[float, ProcedureMemory] | None = None
    for row in rows:
        overlap = tool_similarity(tool_set, row.tool_names)
        if overlap < MIN_TOOL_OVERLAP:
            continue
        similarity = text_similarity(row)
        score = similarity * 0.8 + overlap * 0.2
        if similarity >= min_text_similarity and score >= min_score and (best is None or score > best[0]):
            best = (score, row)
    return best[1] if best is not None else None


def initial_confidence(candidate: ProcedureCandidate) -> float:
    return min(max(candidate.confidence * 0.75, 0.45), 0.70)


def reinforced_confidence(confidence: float | None) -> float:
    return min(max(float(confidence or 0.0), 0.5) + 0.08, 0.98)


def demoted_confidence(confidence: float | None) -> float:
    return max(float(confidence or 0.0) - 0.25, 0.05)


def demoted_status(*, failure_count: int, success_count: int | None) -> str:
    """Negative feedback always drops validation; repeated net failure retires the row."""
    if failure_count >= 3 and failure_count >= int(success_count or 0):
        return PROCEDURE_STATUS_RETIRED
    return PROCEDURE_STATUS_CANDIDATE


def validated_rows_to_retire(rows: Sequence[ProcedureMemory], *, now: datetime) -> list[ProcedureMemory]:
    """Pick idle validated rows plus each guild's lowest-quality overflow beyond the active cap."""
    idle_cutoff = now - VALIDATED_IDLE_RETIREMENT
    retire: list[ProcedureMemory] = []
    by_guild: dict[int, list[ProcedureMemory]] = {}
    for row in rows:
        if as_utc(row.last_retrieved_at or row.last_success_at or row.updated_at) < idle_cutoff:
            retire.append(row)
        else:
            by_guild.setdefault(int(row.guild_id), []).append(row)
    for guild_rows in by_guild.values():
        guild_rows.sort(
            key=lambda row: (quality(row), int(row.times_retrieved or 0), as_utc(row.updated_at)),
            reverse=True,
        )
        retire.extend(guild_rows[MAX_ACTIVE_PROCEDURES_PER_GUILD:])
    return retire
