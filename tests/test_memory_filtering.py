from __future__ import annotations

import json
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace

from nycti.memory.filtering import (
    contains_sensitive_pattern,
    has_emoji_meaning_signal,
    has_explicit_working_memory_directive,
    has_guild_lore_signal,
    has_guild_shared_configuration_signal,
    has_memory_retraction_signal,
    lexical_similarity,
    should_skip_memory_extraction,
)
from nycti.memory.extractor import MemoryCandidate, MemoryExtractor
from nycti.memory.lifecycle import MemoryKind, MemoryOperation
from nycti.memory.profile import (
    clean_profile_markdown,
    strip_noncaller_profile_lines,
)
from nycti.memory.visibility import MemoryVisibility
from nycti.llm.types import LLMResult, LLMUsage


# (case name, message, expected skip, expected reason)
SKIP_CASES: tuple[tuple[str, str, bool, str], ...] = (
    ("low_value_chatter", "lol", True, "low_value"),
    ("preference_signal", "I prefer crunchy tacos over soft tacos.", False, "candidate"),
    ("project_signal", "I'm working on a retro racing game after work.", False, "candidate"),
    ("first_person_location", "I live in Chicago", False, "candidate"),
    ("first_person_diet", "I am vegetarian", False, "candidate"),
    ("first_person_family", "I have two children", False, "candidate"),
    ("first_person_skill", "I code in Rust", False, "candidate"),
    ("ordinary_addressed_question", "What is OpenAI's newest model?", True, "no_durable_signal"),
    ("generic_project_question", "Can you explain the project deadline?", True, "no_durable_signal"),
    ("explicit_memory_update", "Remember that I no longer work at Acme.", False, "candidate"),
    ("goal_signal", "I want to get a job at Optiver.", False, "candidate"),
    (
        "transient_phone_plan_shopping",
        "I want a phone plan that gives me a good iPhone deal.",
        True,
        "transient",
    ),
    ("transient_promo_hunting", "I want a free Apple Watch promotion.", True, "transient"),
    (
        "transient_link_request",
        "Please give me official Cartier product page links for the Tank and Santos.",
        True,
        "transient",
    ),
)

# (case name, local signal detector, text, expected)
SIGNAL_CASES: tuple[tuple[str, Callable[[str], object], str, bool], ...] = (
    (
        "working_with_temporary_scope",
        has_explicit_working_memory_directive,
        "Remember that I am using Zed for the next 7 days.",
        True,
    ),
    ("working_without_temporary_scope", has_explicit_working_memory_directive, "Remember that I use Zed.", False),
    ("retraction_first_person", has_memory_retraction_signal, "I no longer work at Acme.", True),
    ("retraction_third_person", has_memory_retraction_signal, "MemberA no longer works at Acme.", False),
    ("lore_group_convention", has_guild_lore_signal, "We always call broken deploys a moon launch.", True),
    ("lore_running_joke", has_guild_lore_signal, "That is a running joke in this server.", True),
    ("lore_personal_fact", has_guild_lore_signal, "MemberC likes mechanical keyboards.", False),
    (
        "emoji_custom_with_explanation",
        has_emoji_meaning_signal,
        "We use <:fatfroghmm:900000629420261812> when something is confusing.",
        True,
    ),
    ("emoji_shortcode_means", has_emoji_meaning_signal, ":fatfrognod: means strong agreement.", True),
    ("non_ascii_shortcode", has_emoji_meaning_signal, ":\u0130\u0131: means yes", False),
    ("emoji_without_explanation", has_emoji_meaning_signal, "yeah sure <:fatfrognod:123>", False),
    (
        "shared_config_going_forward",
        has_guild_shared_configuration_signal,
        "Going forward, include NVDA and MU in market reports.",
        True,
    ),
    ("shared_config_our_watchlist", has_guild_shared_configuration_signal, "Use this as our shared watchlist.", True),
    ("shared_config_personal", has_guild_shared_configuration_signal, "I personally follow NVDA and MU.", False),
)


class MemoryFilteringTests(unittest.TestCase):
    def test_sensitive_content_is_rejected(self) -> None:
        self.assertTrue(contains_sensitive_pattern("my password is swordfish123"))
        self.assertEqual(should_skip_memory_extraction("my API key is sk-1234567890abc")[1], "sensitive")
        self.assertEqual(
            should_skip_memory_extraction("I own 500 shares of NVDA at a $90 cost basis.")[1],
            "sensitive",
        )
        for text in (
            "My net worth target is $20 million.",
            "I weigh 205 pounds.",
            "I am converting to Islam.",
            "I cannot trade company derivatives.",
        ):
            with self.subTest(text=text):
                self.assertTrue(contains_sensitive_pattern(text))

    def test_explicit_correction_reaches_classifier_without_weakening_safety(self) -> None:
        self.assertEqual(
            (False, "explicit_correction"),
            should_skip_memory_extraction("suxx2succ", correction_context=True),
        )
        self.assertEqual(
            "sensitive",
            should_skip_memory_extraction(
                "the corrected API key is sk-1234567890abc",
                correction_context=True,
            )[1],
        )

    def test_should_skip_memory_extraction_classifies_messages(self) -> None:
        for name, message, expected_skip, expected_reason in SKIP_CASES:
            with self.subTest(name, message=message):
                skip, reason = should_skip_memory_extraction(message)
                self.assertEqual(expected_skip, skip)
                self.assertEqual(expected_reason, reason)

    def test_local_signals_require_explicit_language(self) -> None:
        for name, detector, text, expected in SIGNAL_CASES:
            with self.subTest(name, text=text):
                self.assertEqual(expected, bool(detector(text)))

    def test_lexical_similarity_prefers_overlap(self) -> None:
        high = lexical_similarity(
            "What games do I like to play on Friday nights?",
            "Prefers co-op horror games on Friday nights.",
            ["games", "friday"],
        )
        low = lexical_similarity(
            "What games do I like to play on Friday nights?",
            "Owns a blue road bike for weekend rides.",
            ["bike"],
        )
        self.assertGreater(high, low)

    def test_clean_profile_markdown_normalizes_and_caps(self) -> None:
        cleaned = clean_profile_markdown("```markdown\n-  likes   direct answers\n- works on Nycti\n```")
        self.assertEqual(cleaned, "- likes direct answers\n- works on Nycti")
        self.assertEqual(len(clean_profile_markdown("x" * 2000)), 1600)

    def test_strip_noncaller_profile_lines_removes_mention_markers(self) -> None:
        cleaned = strip_noncaller_profile_lines(
            "- Likes concise replies\n- MemberB is @MemberB (user_id=456)\n- Works on Nycti"
        )
        self.assertEqual(cleaned, "- Likes concise replies\n- Works on Nycti")


def _payload(
    category: str,
    memory: str,
    tags: list[str],
    visibility: str,
    *,
    should_store: object = True,
    confidence: float = 0.95,
    contains_sensitive: object = False,
    **typed: object,
) -> str:
    return json.dumps(
        {
            "should_store": should_store,
            "confidence": confidence,
            "category": category,
            "memory": memory,
            "tags": tags,
            "visibility": visibility,
            "contains_sensitive": contains_sensitive,
            **typed,
        }
    )


def _extractor(client: _MemoryLLMClient) -> MemoryExtractor:
    return MemoryExtractor(
        SimpleNamespace(openai_memory_model="memory-model", memory_confidence_threshold=0.78),
        client,
    )


async def _extract_one(
    client: _MemoryLLMClient, message: str, context: str = "", **kwargs: bool,
) -> MemoryCandidate | None:
    candidates, _ = await _extractor(client).extract_many(
        current_message=message, recent_context=context, **kwargs,
    )
    return candidates[0] if candidates else None


@dataclass(frozen=True)
class _ExtractCase:
    name: str
    payload: str
    message: str
    context: str = ""
    correction_context: bool = False
    # None means extract() must reject the candidate.
    expect: Mapping[str, object] | None = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    summary_contains: str = ""
    system_prompt: str = ""
    user_prompt: str = ""


@dataclass(frozen=True)
class _ManyCase:
    name: str
    payload: str
    message: str
    context: str = ""
    # attribute -> expected per-candidate values, in order.
    expect: Mapping[str, list[object]] = field(default_factory=dict)
    tags_each: tuple[str, ...] = ()
    system_prompt: str = ""


_RETRACT_EMPLOYER = _payload(
    "project", "", ["employer"], "private",
    memory_kind="fact", operation="retract", predicate="employer", value="",
)
_WORKING_EDITOR = _payload(
    "plan", "Using Zed for a migration", ["editor"], "private",
    memory_kind="working", operation="upsert", predicate="migration_editor", value="Zed", ttl_days=7,
)

SCOPE_CASES = (
    _ExtractCase(
        "explicit_group_convention_becomes_lore",
        _payload("lore", "Calls broken deploys moon launches", ["deploy"], "lore"),
        "We always call broken deploys a moon launch.",
        context="MemberB: the deploy failed again",
        expect={"suggested_visibility": MemoryVisibility.LORE},
        tags=("server_convention",),
        system_prompt="current message is authored by the memory owner",
    ),
    _ExtractCase(
        "explicit_emoji_meaning_becomes_typed_lore",
        _payload(
            "lore", "Use fatfroghmm when something is confusing", [], "lore",
            confidence=0.96, memory_kind="lore", operation="upsert", predicate="emoji_meaning",
            value="thinking about or confused by something", emoji_name="fatfroghmm",
        ),
        "We use <:fatfroghmm:900000629420261812> when something is confusing.",
        expect={
            "predicate": "emoji_meaning_fatfroghmm",
            "memory_kind": MemoryKind.LORE,
            "suggested_visibility": MemoryVisibility.LORE,
        },
        tags=("emoji_meaning",),
        summary_contains=":fatfroghmm:",
    ),
    _ExtractCase(
        "personal_fact_not_auto_promoted_to_lore",
        _payload("preference", "Prefers dark mode", ["theme"], "lore"),
        "I prefer dark mode.",
        context="MemberA: everyone should use it",
        expect={"suggested_visibility": MemoryVisibility.PRIVATE},
    ),
    _ExtractCase(
        "short_reported_correction_becomes_corrected_lore",
        _payload(
            "lore", "MemberA says suxx2succ", ["catchphrase"], "lore",
            confidence=0.96, memory_kind="lore", operation="upsert", predicate="MemberA_catchphrase",
            value="suxx2succ", related_entities=["MemberA"],
        ),
        "suxx2succ",
        context="MemberB: What would MemberA say?\nNycti: Buy semis.",
        correction_context=True,
        expect={"suggested_visibility": MemoryVisibility.LORE, "predicate": "membera_catchphrase"},
        tags=("corrected",),
        user_prompt="Explicit correction context: yes",
    ),
)

NORMALIZATION_CASES = (
    _ExtractCase(
        "string_false_is_not_treated_as_true",
        _payload(
            "preference", "Should not store", [], "private",
            should_store="false", confidence=0.99, contains_sensitive="false",
        ),
        "I prefer this long enough candidate message.",
        expect=None,
    ),
    _ExtractCase(
        "typed_fact_fields_are_normalized",
        _payload(
            "preference", "Prefers Zed", ["editor"], "private",
            memory_kind="fact", operation="upsert", predicate="Preferred Editor", value="Zed",
            related_entities=["Zed Editor", "Zed Editor"],
        ),
        "I prefer Zed for coding.",
        context="MemberA: Helix is better",
        expect={
            "memory_kind": MemoryKind.FACT,
            "operation": MemoryOperation.UPSERT,
            "predicate": "preferred_editor",
            "object_text": "Zed",
            "related_entities": ("zed_editor",),
        },
    ),
    _ExtractCase(
        "retraction_with_current_message_signal",
        _RETRACT_EMPLOYER,
        "I no longer work at Acme.",
        context="MemberA: still works at Acme",
        expect={"operation": MemoryOperation.RETRACT},
    ),
    _ExtractCase(
        "retraction_signal_only_in_context_is_rejected",
        _RETRACT_EMPLOYER,
        "I am discussing my ongoing Acme project.",
        context="MemberA: I no longer work at Acme",
        expect=None,
    ),
    _ExtractCase(
        "working_kind_without_temporary_request_is_durable",
        _WORKING_EDITOR,
        "Remember that I use Zed for migrations.",
        expect={"memory_kind": MemoryKind.FACT, "ttl_days": None},
    ),
    _ExtractCase(
        "temporary_request_cannot_be_saved_forever",
        _payload("plan", "Using Zed for a migration", ["editor"], "private",
                 memory_kind="working", operation="upsert", predicate="migration_editor", value="Zed"),
        "Remember that I use Zed for the next 7 days.",
        expect=None,
    ),
    _ExtractCase(
        "working_kind_with_explicit_temporary_request",
        _WORKING_EDITOR,
        "Remember that I use Zed for the next 7 days.",
        expect={"memory_kind": MemoryKind.WORKING, "ttl_days": 7},
    ),
)

TICKER_CASES = (
    _ManyCase(
        "explicit_ticker_interests_become_independently_keyed",
        _payload(
            "preference", "Follows NVDA and AMD", ["stocks"], "private",
            confidence=0.96, memory_kind="fact", operation="upsert", predicate="stock_ticker_interest",
            value="NVDA, AMD", related_entities=["NVDA", "AMD"],
            ticker_symbols=["nvda", "AMD", "NVDA", "MSFT"],
        ),
        "I follow NVDA and AMD closely.",
        expect={
            "object_text": ["NVDA", "AMD"],
            "predicate": ["stock_ticker_interest_nvda", "stock_ticker_interest_amd"],
            "category": ["preference", "preference"],
        },
        tags_each=("watchlist",),
        system_prompt="Never store holdings",
    ),
    _ManyCase(
        "explicit_shared_report_tickers_become_guild_shared",
        _payload(
            "preference", "Use NVDA and MU in market reports", ["stocks"], "guild_shared",
            confidence=0.96, memory_kind="fact", operation="upsert",
            predicate="shared_market_report_ticker", value="NVDA, MU",
            related_entities=["NVDA", "MU"], ticker_symbols=["NVDA", "MU"],
        ),
        "Going forward, include NVDA and MU in market reports.",
        expect={
            "suggested_visibility": [MemoryVisibility.GUILD_SHARED, MemoryVisibility.GUILD_SHARED],
            "predicate": ["shared_market_report_ticker_nvda", "shared_market_report_ticker_mu"],
        },
    ),
    _ManyCase(
        "context_speaker_alias_is_not_an_implicit_ticker",
        _payload(
            "preference", "Use MemberB in market reports", ["stocks"], "guild_shared",
            confidence=0.96, memory_kind="fact", operation="upsert",
            predicate="shared_market_report_ticker", value="MemberB", ticker_symbols=["MemberB"],
        ),
        "you forgot MemberB also",
        context="MemberB: just give the tickers we care about",
        expect={"predicate": []},
    ),
    _ManyCase(
        "explicit_dollar_ticker_can_match_a_speaker_alias",
        _payload(
            "preference", "Use ABC in market reports", ["stocks"], "guild_shared",
            confidence=0.96, memory_kind="fact", operation="upsert",
            predicate="shared_market_report_ticker", value="ABC", ticker_symbols=["ABC"],
        ),
        "Going forward, add $ABC to our shared market report watchlist.",
        context="ABC: just give the tickers we care about",
        expect={"predicate": ["shared_market_report_ticker_abc"]},
    ),
    _ManyCase(
        "personal_ticker_interest_not_promoted_to_guild_shared",
        _payload(
            "preference", "Follows NVDA", ["stocks"], "guild_shared",
            confidence=0.96, memory_kind="fact", operation="upsert",
            predicate="stock_ticker_interest", value="NVDA", ticker_symbols=["NVDA"],
        ),
        "I personally follow NVDA.",
        expect={"suggested_visibility": [MemoryVisibility.PRIVATE]},
    ),
    _ManyCase(
        "ticker_interest_retraction_targets_only_named_ticker",
        _payload(
            "preference", "", ["stocks"], "private",
            confidence=0.96, memory_kind="fact", operation="retract",
            predicate="stock_ticker_interest", value="", ticker_symbols=["NVDA"],
        ),
        "I no longer follow NVDA.",
        expect={
            "operation": [MemoryOperation.RETRACT],
            "predicate": ["stock_ticker_interest_nvda"],
            "object_text": ["NVDA"],
        },
    ),
)


class MemoryExtractorScopeTests(unittest.IsolatedAsyncioTestCase):
    def _assert_value(self, expected: object, actual: object) -> None:
        if isinstance(expected, MemoryVisibility):
            self.assertIs(expected, actual)
        else:
            self.assertEqual(expected, actual)

    async def _run_extract_cases(self, cases: tuple[_ExtractCase, ...]) -> None:
        for case in cases:
            with self.subTest(case.name):
                client = _MemoryLLMClient(case.payload)
                kwargs = {"correction_context": True} if case.correction_context else {}
                candidate = await _extract_one(client, case.message, case.context, **kwargs)
                if case.expect is None:
                    self.assertIsNone(candidate)
                    continue
                self.assertIsNotNone(candidate)
                assert candidate is not None
                for attribute, expected in case.expect.items():
                    self._assert_value(expected, getattr(candidate, attribute))
                for tag in case.tags:
                    self.assertIn(tag, candidate.tags)
                if case.summary_contains:
                    self.assertIn(case.summary_contains, candidate.summary)
                if case.system_prompt:
                    self.assertIn(case.system_prompt, client.system_prompt)
                if case.user_prompt:
                    self.assertIn(case.user_prompt, client.user_prompt)

    async def test_invalid_model_judgments_never_authorize_writes(self) -> None:
        valid = json.loads(_payload("preference", "Prefers dark mode", ["theme"], "private"))
        for key, value in (
            ("confidence", "NaN"), ("confidence", True), ("confidence", float("inf")),
            ("confidence", 101), ("contains_sensitive", None), ("contains_sensitive", "uncertain"),
            ("tags", None), ("memory", ["text"]),
        ):
            with self.subTest(field=key, value=value):
                client = _MemoryLLMClient(json.dumps({**valid, key: value}))
                candidate = await _extract_one(client, "Remember I prefer dark mode.")
                self.assertIsNone(candidate)

    async def test_memory_content_limits_preserve_more_bounded_detail(self) -> None:
        payload = _payload(
            "preference",
            "x" * 500,
            [f"tag-{index}-" + ("y" * 50) for index in range(12)],
            "private",
        )

        candidate = await _extract_one(_MemoryLLMClient(payload), "I prefer " + ("detailed context " * 60))

        assert candidate is not None
        self.assertEqual(320, len(candidate.summary))
        self.assertEqual(320, len(candidate.object_text))
        self.assertEqual(600, len(candidate.source_excerpt))
        self.assertEqual(8, len(candidate.tags))
        self.assertTrue(all(len(tag) <= 40 for tag in candidate.tags))

    async def test_extract_gates_lore_and_private_visibility(self) -> None:
        await self._run_extract_cases(SCOPE_CASES)

    async def test_extract_normalizes_kind_operation_and_typed_fields(self) -> None:
        await self._run_extract_cases(NORMALIZATION_CASES)

    async def test_unexplained_emoji_cannot_be_saved_as_a_meaning(self) -> None:
        client = _MemoryLLMClient(
            _payload(
                "lore", "Means agreement", ["emoji_meaning"], "lore",
                confidence=0.96, memory_kind="lore", value="agreement", emoji_name="fatfrognod",
            )
        )

        candidates, result = await _extractor(client).extract_many(
            current_message="yeah sure <:fatfrognod:900000223487502401>",
            recent_context="",
        )

        self.assertEqual([], candidates)
        self.assertIsNone(result)

    async def test_ticker_symbols_are_keyed_scoped_and_validated(self) -> None:
        for case in TICKER_CASES:
            with self.subTest(case.name):
                client = _MemoryLLMClient(case.payload)
                candidates, _ = await _extractor(client).extract_many(
                    current_message=case.message,
                    recent_context=case.context,
                )
                for attribute, expected in case.expect.items():
                    actual = [getattr(candidate, attribute) for candidate in candidates]
                    self.assertEqual(expected, actual)
                    for expected_value, actual_value in zip(expected, actual):
                        self._assert_value(expected_value, actual_value)
                for tag in case.tags_each:
                    self.assertTrue(all(tag in candidate.tags for candidate in candidates))
                if case.system_prompt:
                    self.assertIn(case.system_prompt, client.system_prompt)


class _MemoryLLMClient:
    def __init__(self, text: str) -> None:
        self.text = text
        self.system_prompt = ""
        self.user_prompt = ""

    def is_model_available(self, _model: str) -> bool:
        return True

    async def complete_chat(self, **kwargs):  # type: ignore[no-untyped-def]
        self.system_prompt = kwargs["messages"][0]["content"]
        self.user_prompt = kwargs["messages"][1]["content"]
        return LLMResult(
            text=self.text,
            usage=LLMUsage(
                feature="memory_extract",
                model="memory-model",
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                estimated_cost_usd=0,
            ),
        )


if __name__ == "__main__":
    unittest.main()
