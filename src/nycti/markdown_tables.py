"""Markdown table recognition shared by text and image renderers."""
import re


def is_table_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.count("|") >= 2 and not stripped.startswith("```")


def is_table_separator(line: str) -> bool:
    return bool(re.fullmatch(r"\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)+\s*\|?", line.strip()))


def is_table_header(lines: list[str], index: int) -> bool:
    return index + 1 < len(lines) and is_table_row(lines[index]) and is_table_separator(lines[index + 1])


def split_table_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]
