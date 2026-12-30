import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import httpx

from nycti_benchmarks.budget import BudgetStop
from nycti_benchmarks.memory_cases import SCENES, Turn
from nycti_benchmarks.memory_eval import simulate_scene
from nycti_benchmarks.memory_provider import LUNA, SOL, SONNET, MemoryModelClient, Spending


def answers():
    def fact(key, summary, **attrs):
        return dict(predicate=key, value=summary, memory=summary, confidence=0.96, category="preference",
                    tags=[]) | attrs

    valid = {
        "preference": [fact("editor", "Prefers Helix")],
        "different-member": [fact("editor", "Prefers Vim")],
        "correction": [fact("editor", "Prefers Zed")],
        "retraction": [fact("editor", "", operation="retract")],
        "permanent": [fact("response_length", "Likes concise answers")],
        "ticker-interests": [fact("stock_ticker_interest", "Tracks AMD and MU", ticker_symbols=["AMD", "MU"])],
        "temporary": [fact("release", "Quartz release", ttl_days=2, category="project")],
        "split-scopes": [fact("os", "Likes Arch Linux"), fact("reports", "The printer eats reports",
                         category="lore", visibility="lore", tags=["inside_joke"])],
        "emoji": [fact("paperjam", "the build is broken", category="lore", visibility="lore",
                       emoji_name="paperjam")],
        "current-author": [fact("editor_theme", "Likes the Nord theme")],
    }
    for steps in SCENES.values():
        for step in steps:
            if not isinstance(step, Turn) or step.blocked:
                continue
            facts = valid.get(step.name, [])
            for i, item in enumerate(facts):
                item["evidence"] = step.message.split(". ")[i].removesuffix(".") + "."
            yield dict(should_store=bool(facts), contains_sensitive=False, facts=facts)
    yield dict(should_consolidate=True, summary="Aurora uses Rust and Vulkan.", source_ids=[2, 3])


class SimulatorMemoryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.log = self.enterContext((root / "ledger.jsonl").open("x+"))
        self.spend = Spending(self.log, 1_000_000)
        self.keys = {"OPENAI_API_KEY": "offline", "ANTHROPIC_API_KEY": "offline"}

    async def test_all_scenes_with_real_writer_retrieval_and_both_wire_formats(self):
        scripted = answers()
        routes = []
        def serve(request):
            self.assertEqual(8.0, request.extensions["timeout"]["read"])
            body = json.loads(request.content)
            model, text = body["model"], json.dumps(next(scripted))
            routes.append(model)
            usage = dict(input_tokens=900, output_tokens=120)
            if model == SONNET:
                self.assertEqual("medium", body["output_config"]["effort"])
                return httpx.Response(200, json=dict(model=model, content=[dict(type="text", text=text)],
                                                      stop_reason="end_turn", usage=usage))
            self.assertEqual("medium", body["reasoning"]["effort"])
            self.assertFalse(body["store"])
            self.assertNotIn("extra_body", body)
            usage["input_tokens_details"] = dict(cached_tokens=400, cache_write_tokens=100)
            output = [dict(type="message", content=[dict(type="output_text", text=text)])]
            return httpx.Response(200, json=dict(model=model, status="completed", output=output, usage=usage))

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            client = MemoryModelClient(http, self.keys, self.spend)
            for i, name in enumerate((*SCENES, "consolidation")):
                observations = await simulate_scene(name, (SOL, SONNET, LUNA)[i % 3], client)
                self.assertEqual({}, {r["name"]: r["failures"] for r in observations if r["failures"]})
        self.assertEqual({SOL, SONNET, LUNA}, set(routes))
        self.assertIsNone(next(scripted, None))
        self.assertEqual(0, self.spend.held)
        self.assertEqual(sum(c["cost_micro_usd"] for c in client.calls), self.spend.settled)
        self.assertEqual(2290, client.calls[0]["cost_micro_usd"])
        self.log.seek(0)
        holds = [json.loads(line)["reserve_micro_usd"] for line in self.log if "reserve_micro_usd" in line]
        self.assertTrue(all(hold >= call["cost_micro_usd"] for hold, call in zip(holds, client.calls, strict=True)))

    async def test_no_credit_for_invalid_abstention_or_timeout_and_no_retries(self):
        def serve(request):
            if self.spend.count == 1:
                raise httpx.ReadTimeout("offline")
            return httpx.Response(200, json=dict(model=SONNET, content=[], stop_reason="max_tokens",
                                                  usage=dict(input_tokens=800, output_tokens=560)))
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            client = MemoryModelClient(http, self.keys, self.spend)
            rows = await simulate_scene("style", SONNET, client)
            self.assertTrue(all(r["failures"] for r in rows))
            self.assertEqual(5, self.spend.count)
            self.assertGreater(self.spend.held, 0)
            self.spend.cap = self.spend.held + self.spend.settled + 1
            with self.assertRaises(BudgetStop):
                await simulate_scene("editors", SOL, client)
            self.assertEqual(5, self.spend.count)

    async def test_wrong_provider_response_stops_even_inside_background_writer(self):
        def serve(request):
            self.log.seek(0)
            self.assertIn("reserve_micro_usd", self.log.read())
            return httpx.Response(200, json=dict(model="wrong", usage={}))
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            client = MemoryModelClient(http, self.keys, self.spend)
            with self.assertRaises(BudgetStop):
                await simulate_scene("editors", LUNA, client)
            self.assertGreater(self.spend.held, 0)
            self.assertEqual(0, self.spend.settled)

    async def test_silent_model_does_not_get_credit_for_unwritten_facts_disappearing(self):
        def serve(request):
            text = json.dumps(dict(should_store=False, facts=[]))
            return httpx.Response(200, json=dict(model=SONNET, content=[dict(type="text", text=text)],
                                                  stop_reason="end_turn", usage=dict(input_tokens=800, output_tokens=10)))
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            client = MemoryModelClient(http, self.keys, self.spend)
            rows = await simulate_scene("editors", SONNET, client) + await simulate_scene("project", SONNET, client)
        self.assertEqual({"private", "withdrawn", "after-expiry"}, {r["name"] for r in rows if r["kind"] == "blocked"})
        self.assertTrue(all(r["failures"] for r in rows if r["kind"] in ("save", "update", "recall")))
