import asyncio
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nycti_benchmarks import artifacts
from nycti_benchmarks.contracts import LiveBenchmarkMode, LiveBenchmarkSuiteResult


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, Path("scripts") / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MaintenanceBoundaryTests(unittest.TestCase):
    def test_runtime_metrics_do_not_import_evaluation_package(self):
        result = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); "
             "import nycti.runtime; import nycti.chat.run_telemetry; import nycti.chat.routing_metrics; "
             "assert not any(n.startswith('nycti_benchmarks') for n in sys.modules); "
             "import nycti.bot; import nycti.discord.live_benchmarks; "
             "assert not {'nycti_benchmarks.suite', 'nycti_benchmarks.fixtures'} & sys.modules.keys()"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_context_benchmark_loads_each_revisions_assembly(self):
        benchmark = load_script("benchmark_context_fetch")
        import nycti.context_assembly as installed

        with tempfile.TemporaryDirectory() as temp:
            results = []
            for name in ("before", "after"):
                root = Path(temp) / name
                root.mkdir()
                (root / "context_assembly.py").write_text(f"VERSION = {name!r}")
                (root / "message_context.py").write_text(
                    "from nycti.context_assembly import VERSION as MessageContextCollector"
                )
                results.append(benchmark.load_collector(root, name))
        self.assertEqual(["before", "after"], results)
        self.assertIs(installed, sys.modules["nycti.context_assembly"])

        values = (["context"], ["image"], ["label"])
        old = SimpleNamespace(build_message_context_with_members=AsyncMock(return_value=(*values, [])))
        new = SimpleNamespace(collect=AsyncMock(return_value=installed.AssembledContext(*values)))
        for collector in (old, new):
            self.assertEqual(values, asyncio.run(benchmark.collect_for_comparison(collector, object(), {})))

    def test_cli_validates_comparison_before_starting_a_paid_run(self):
        bench = load_script("run_live_benchmarks")
        with tempfile.TemporaryDirectory() as temp, patch.object(bench, "isolated_agent") as start:
            root = Path(temp)
            args = SimpleNamespace(results=root / "results.md", traces=root / "traces.md",
                                   write_baseline=root / "baseline.json", compare_baseline=root / "baseline.json")
            with self.assertRaisesRegex(ValueError, "distinct files"):
                asyncio.run(bench._run(args))
            args.write_baseline = None
            with self.assertRaises(FileNotFoundError):
                asyncio.run(bench._run(args))
            start.assert_not_called()

    def test_report_writers_create_archive_directories(self):
        result = LiveBenchmarkSuiteResult(
            batch_id="offline", manifest_version=1, mode=LiveBenchmarkMode.FIXTURES,
            attempts=(), started_at=datetime.now(timezone.utc), latency_ms=0,
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(artifacts.subprocess, "check_output", side_effect=FileNotFoundError):
            results = Path(directory) / "results" / "latest" / "results.md"
            traces = Path(directory) / "raw" / "latest" / "traces.md"
            artifacts.write_reports(result, results=results, traces=traces)
            self.assertIn("Benchmark Results", results.read_text())
            self.assertIn("Revision: `unversioned`", traces.read_text())
            body = traces.read_text().split("```json\n", 1)[1].split("\n```", 1)[0]
            self.assertEqual(json.loads(body), [])

    def test_feedback_reader_redacts_trace_by_default_and_clears_only_reviewed_ids(self):
        reader = load_script("read_bad_bot_feedback")
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "archive.db"
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE bad_bot_feedback(feedback_message_id INTEGER PRIMARY KEY, "
                             "created_at DATETIME, feedback_text TEXT, bundle TEXT)")
                conn.executemany("INSERT INTO bad_bot_feedback VALUES (?, '2026-12-10 01:00:00', 'report', ?)",
                                 [(1, "older"), (2, "latest\nagent_messages_and_tool_results\ntrace details")])
                conn.commit()
                for extra, remaining in (([], 2), (["--clear", "--full"], 1)):
                    argv = ["feedback", "--database", str(db), "--limit", "1", *extra]
                    with patch.object(sys, "argv", argv), patch("builtins.print") as output:
                        reader.main()
                    visible = output.call_args_list[0].args[0]
                    self.assertIn("latest", visible)
                    self.assertNotIn("older", visible)
                    self.assertEqual("trace details" in visible, "--full" in extra)
                    self.assertEqual(conn.execute("SELECT count(*) FROM bad_bot_feedback").fetchone()[0], remaining)
                self.assertEqual(conn.execute("SELECT feedback_message_id FROM bad_bot_feedback").fetchone()[0], 1)

    def test_procedure_inventory_is_aggregate_and_read_only(self):
        profiler = load_script("profile_latency")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.db"
            with sqlite3.connect(path) as db:
                db.executescript(
                    "CREATE TABLE message_debug_events(source_message_id,part,latency_ms,created_at);"
                    "CREATE TABLE usage_events(feature,total_tokens,created_at);"
                    "CREATE TABLE tool_call_events(tool_name,status,latency_ms,created_at);"
                    "CREATE TABLE procedure_memories(status,times_retrieved,last_retrieved_at,steps);"
                    "INSERT INTO procedure_memories VALUES ('candidate',0,NULL,'private recipe');"
                    "INSERT INTO procedure_memories VALUES ('validated',2,'2026-10-01','private recipe');"
                )
            before = path.read_bytes()
            report = profiler.profile(str(path))
            self.assertEqual(path.read_bytes(), before)
            rows = {row['status']: row for row in report['procedure_inventory_all_time']}
            self.assertEqual(rows['validated']['retrievals'], 2)
            self.assertEqual(rows['candidate']['records'], 1)
            self.assertNotIn('private recipe', json.dumps(report))
