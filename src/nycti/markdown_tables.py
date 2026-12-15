"""Markdown table recognition and cell layout shared by text and image renderers."""
from collections.abc import Callable
import re


def is_table_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.count("|") >= 2 and not stripped.startswith("```")


def is_table_separator(line: str) -> bool:
    return bool(re.fullmatch(r"\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)+\s*\|?", line.strip()))


def table_rows(lines: list[str], *, skip_separators: bool = False) -> list[list[str]]:
    """Split table lines into stripped cells padded to a shared column count."""
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in lines
        if not (skip_separators and is_table_separator(line))
    ]
    column_count = max((len(row) for row in rows), default=0)
    return [row + [""] * (column_count - len(row)) for row in rows]


def replace_tables(text: str, render: Callable[[list[str]], str | None], *, skip_fences: bool = False) -> str:
    """Replace each header/separator/body block with ``render(header + body)``; ``None`` keeps it."""
    lines = text.splitlines()
    output: list[str] = []
    index = 0
    in_fence = False
    while index < len(lines):
        line = lines[index]
        if skip_fences and line.strip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and index + 1 < len(lines) and is_table_row(line) and is_table_separator(lines[index + 1]):
            end = index + 2
            while end < len(lines) and is_table_row(lines[end]):
                end += 1
            rendered = render([line, *lines[index + 2:end]])
            output.extend(lines[index:end] if rendered is None else [rendered])
            index = end
            continue
        output.append(line)
        index += 1
    return "\n".join(output)
