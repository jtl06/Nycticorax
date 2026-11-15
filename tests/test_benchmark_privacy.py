"""Prevent real Discord snowflakes from returning to public benchmark fixtures."""
from pathlib import Path
import re
import unittest


SNOWFLAKE_RE = re.compile(r"(?<!\d)(?<!\d\.)\d{17,20}(?!\d)")


class BenchmarkPrivacyTests(unittest.TestCase):
    def test_public_benchmark_ids_use_reserved_synthetic_namespace(self):
        paths = [*Path("benchmarks").rglob("*.json"), *Path("benchmarks").rglob("*.jsonl"),
                 *Path("benchmarks").rglob("*.md"),
                 *Path(".").glob("benchmark*.md"), Path("example_prompt.md")]
        offenders = []
        for path in paths:
            ids = SNOWFLAKE_RE.findall(path.read_text())
            if any(not value.startswith("900000") for value in ids):
                offenders.append(str(path))
        self.assertEqual(offenders, [])

    def test_full_precision_decimal_is_not_a_discord_identity(self):
        self.assertEqual([], SNOWFLAKE_RE.findall("percent: 0.08999999999999009"))
        self.assertEqual(["123456789012345678"], SNOWFLAKE_RE.findall("<@123456789012345678>"))
