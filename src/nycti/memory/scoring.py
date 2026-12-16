from __future__ import annotations

from math import hypot, isfinite
from operator import mul


def cosine_similarity(
    left: list[float] | None, right: list[float] | None, *, left_norm: float | None = None,
) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    magnitude = (hypot(*left) if left_norm is None else left_norm) * hypot(*right)
    if not magnitude or not isfinite(magnitude):
        return 0.0
    return sum(map(mul, left, right)) / magnitude
