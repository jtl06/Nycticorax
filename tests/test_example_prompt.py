from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import unittest


class ExamplePromptTests(unittest.TestCase):
    def test_example_uses_live_system_prompt_and_synthetic_identity(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        script_path = repo_root / "scripts" / "generate_example_prompt.py"
        spec = importlib.util.spec_from_file_location("generate_example_prompt", script_path)
        self.assertIsNotNone(spec)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        self.assertIsNotNone(spec.loader)
        assert spec.loader is not None
        spec.loader.exec_module(module)

        from nycti.prompts import get_system_prompt
        from nycti.chat.tools.registry import build_chat_tools
        from test_benchmark_privacy import SNOWFLAKE_RE

        example = module.generate_example_prompt()
        self.assertIn(get_system_prompt(), example)
        self.assertIn("MemberC", example)
        self.assertTrue(all(value.startswith("900000") for value in SNOWFLAKE_RE.findall(example)))
        self.assertIn("## Message 3: user", example)
        schemas = json.loads(example.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(schemas, build_chat_tools())


if __name__ == "__main__":
    unittest.main()
