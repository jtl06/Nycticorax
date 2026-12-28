"""Exercise strict Responses payloads, not only omitted optional arguments."""
import json
import unittest

from nycti.chat.tools.registry import TOOL_SPECS


class ToolSchemaContractTests(unittest.TestCase):
    def test_integer_boundaries_are_the_same_for_schema_and_parser(self):
        for name, key, required in (
            ("price_hist", "outputsize", {"symbol": "AAPL"}),
            ("annual_perf", "start_year", {"symbols": ["AAPL"]}),
            ("channel_ctx", "multiplier", {"mode": "raw"}),
        ):
            spec = TOOL_SPECS[name]
            bounds = spec.parameters["properties"][key]
            low, high = bounds["minimum"], bounds["maximum"]
            for value in (low - 1, low, high, high + 1):
                with self.subTest(tool=name, value=value):
                    parsed = spec.parse_arguments(json.dumps({**required, key: value}))
                    self.assertEqual(low <= value <= high, parsed is not None)

    def test_every_parser_accepts_null_for_its_optional_schema_fields(self):
        samples = {
            "watchlist": {"action": "get", "finish": True},
            "profile_update": {"action": "remove", "old_text": "An old title"},
            "market_report": {"finish": True},
            "earnings_card": {"symbol": "AAA", "period": "Q3 FY2026", "basis": "Adjusted",
                              "release_url": "https://example.invalid/report"},
            "market_watch": {"kind": "price", "comparison": "below", "target": "120", "symbol": "AAA"},
            "watch_page": {"url": "https://example.org/releases", "event": "results published"},
            "skill": {"name": "earnings brief", "action": "load"},
            "quote": {"symbols": ["NVDA"]},
            "web": {"queries": ["company earnings"]},
            "price_hist": {"symbols": ["NVDA"]},
            "annual_perf": {"symbols": ["NVDA"]},
            "channel_ctx": {"mode": "raw"},
            "img_search": {"query": "mountain"},
            "url_extract": {"url": "https://example.com"},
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
                self.assertIsInstance(spec.parse_arguments(json.dumps(payload)), spec.inputs)
                self.assertEqual(list(properties), spec.parameters["required"])
                self.assertFalse(spec.parameters["additionalProperties"])
                self.assertIs(spec.openai_schema()["function"]["strict"], True)

    def test_malformed_or_ambiguous_write_inputs_never_become_action_arguments(self):
        # Raw JSON: duplicate keys and surrounding text cannot be expressed as dicts.
        for name, arguments in (
            ("watchlist", '{"action":" replace ","finish":true}'),
            ("watchlist", '{"action":"replace","symbols":null}'),
            ("watchlist", '{"action":"reset","user_id":"123"}'),
            ("watchlist", '{"action":"replace","symbols":["A"],"symbols":["B"]}'),
            ("profile_update", '{"action":"remove","old_text":"old","user_id":2}'),
            ("profile_update", '{"action":"remove","old_text":"old","new_text":"new"}'),
            ("profile_update", '{"action":"replace","old_text":"old","new_text":null}'),
            ("profile_update", '{"action":"add","new_text":"new","also_remove":["old"]}'),
            ("profile_update", '{"action":"remove","old_text":"old","also_remove":[null]}'),
            ("profile_update", '{"action":"remove","old_text":"old","also_remove":[""]}'),
            ("profile_update", '{"action":"remove","old_text":"old","also_remove":["two\\nlines"]}'),
            ("profile_update", '{"action":"add","new_text":"one\\ntwo"}'),
            ("send_msg", '{"channel":"alerts","message":{"nested":"value"}}'),
            ("send_msg", '{"channel":"a","channel":"b","message":"go"}'),
            ("reminder", '{"message":"check","remind_at":false}'),
            ("reminder", 'prefix {"message":"call","remind_at":"2026-03-22"}'),
            ("report_issue", '{"reason":"wrong","source_message_id":"42"}'),
            ("skill", '{"name":"weekly","action":"save","steps":[]}'),
            ("skill", '{"name":"weekly","action":"forget","user_id":2}'),
            ("watch_page", '{"url":"https://example.org","event":"results","hours":25}'),
            ("watch_page", '{"url":"https://example.org","event":"results","channel_id":2}'),
        ):
            with self.subTest(name=name, arguments=arguments):
                self.assertIsNone(TOOL_SPECS[name].parse_arguments(arguments))
