"""Prevent real Discord snowflakes from returning to public benchmark fixtures."""
import json
from pathlib import Path
import re
import unittest

from nycti.llm.tool_calls import argument_digest


SNOWFLAKE_RE = re.compile(r"(?<!\d)(?<!\d\.)\d{17,20}(?!\d)")
HASH_LINE = re.compile(r'^[ \t]*"argument_hash": "([a-f0-9]{64})",?$', re.MULTILINE)


def public_text(text: str) -> str:
    """Ignore digit runs in verified SHA-256 fields only. Keep prompts, answers and arguments intact."""
    if not HASH_LINE.search(text):
        return text
    try:
        rows = json.loads(text.partition("```json\n")[2].rsplit("\n```", 1)[0])
        verified = {
            argument_digest(json.dumps(call["arguments"]))
            for row in rows for call in row["metrics"]["_diagnostic_tool_fixtures_json"]
            if isinstance(call["arguments"], dict)
        }
    except (ValueError, KeyError, TypeError):
        return text
    return HASH_LINE.sub(lambda m: "" if m[1] in verified else m[0], text)


class BenchmarkPrivacyTests(unittest.TestCase):
    def test_public_benchmark_ids_use_reserved_synthetic_namespace(self):
        paths = [*Path("benchmarks").rglob("*.json"), *Path("benchmarks").rglob("*.jsonl"),
                 *Path("benchmarks").rglob("*.md"),
                 *Path(".").glob("benchmark*.md")]
        offenders = []
        for path in paths:
            ids = SNOWFLAKE_RE.findall(public_text(path.read_text()))
            if any(not value.startswith("900000") for value in ids):
                offenders.append(str(path))
        self.assertEqual(offenders, [])

    def test_full_precision_decimal_is_not_a_discord_identity(self):
        self.assertEqual([], SNOWFLAKE_RE.findall("percent: 0.08999999999999009"))
        self.assertEqual(["123456789012345678"], SNOWFLAKE_RE.findall("<@123456789012345678>"))

    def test_verified_hash_does_not_exempt_a_mention_or_unverified_hash(self):
        args = {"url": "https://bench.nycti.invalid/filings/wv"}
        digest = argument_digest(json.dumps(args))
        suspect = "123456789012345678"
        record = {"metrics": {"_diagnostic_tool_fixtures_json": [{"arguments": args}]},
                  "argument_hash": digest, "answer": f"<@{suspect}>",
                  "other": {"argument_hash": "a" * 46 + suspect}}
        text = public_text("```json\n" + json.dumps([record], indent=2) + "\n```")
        self.assertNotIn(digest, text)
        self.assertEqual([suspect, suspect], SNOWFLAKE_RE.findall(text))
