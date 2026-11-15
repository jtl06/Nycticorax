"""Exercise strict Responses payloads, not only omitted optional arguments."""
import json
import unittest

from nycti.chat.tools.registry import TOOL_SPECS


class ToolSchemaContractTests(unittest.TestCase):
    def test_every_parser_accepts_null_for_its_optional_schema_fields(self):
        samples = {
            "watchlist": {"action": "get", "finish": True},
            "market_report": {"finish": True},
            "quote": {"symbols": ["NVDA"]},
            "web": {"queries": ["company earnings"]},
            "price_hist": {"symbols": ["NVDA"]},
            "annual_perf": {"symbols": ["NVDA"]},
            "channel_ctx": {"mode": "raw"},
            "img_search": {"query": "mountain"},
            "url_extract": {"url": "https://example.com"},
            "browser_extract": {"url": "https://example.com"},
            "yt_transcript": {"url": "https://www.youtube.com/watch?v=abcdefghijk"},
            "calc": {"code": "result = 1"},
            "memory_search": {"query": "project"},
            "deep_research": {"question": "Compare current company earnings"},
            "report_issue": {"reason": "Wrong session in the last reply"},
            "reminder": {"message": "Check results", "remind_at": "2026-12-01T12:00:00Z"},
            "send_msg": {"channel": "bot-test", "message": "hello"},
        }
        self.assertEqual(set(TOOL_SPECS), set(samples))
        for name, sample in samples.items():
            with self.subTest(tool=name):
                spec = TOOL_SPECS[name]
                properties = spec.parameters["properties"]
                payload = dict(sample)
                for field, schema in properties.items():
                    if field not in payload:
                        self.assertIn("null", schema["type"], f"missing semantic required {name}.{field}")
                        payload[field] = None
                self.assertEqual(set(properties), set(payload))
                self.assertIsNotNone(spec.parse_arguments(json.dumps(payload)))
