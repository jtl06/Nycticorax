from pathlib import Path
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, insert
from sqlalchemy.exc import OperationalError

from nycti.db.inspection import inspection_connection
from nycti.db.models import Base, AgentRunEvent, AgentStepEvent, BadBotFeedbackRecord, Memory

from scripts.collect_maintenance_snapshot import collect_snapshot, write_snapshot


class MaintenanceSnapshotTests(unittest.TestCase):
    def test_live_schema_read_only_scoping_and_bundles(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "report #1.db"
            engine = create_engine(f"sqlite:///{source}")
            now = datetime.now(timezone.utc)
            with engine.begin() as db:
                Base.metadata.create_all(db)
                for guild in (42, 90):
                    db.execute(insert(BadBotFeedbackRecord).values(
                        feedback_message_id=guild, guild_id=guild, channel_id=1, source_message_id=1,
                        feedback_user_id=3, source_user_id=2, source_message_url="", feedback_message_url="",
                        feedback_text=f"review {guild}", bundle=f"private trace {guild}",
                    ))
                    for i, (age, latency) in enumerate(((0, 100), (0, 300), (2, 9999))):
                        db.execute(insert(AgentRunEvent).values(
                            run_id=f"{guild}-{i}", latency_ms=latency, guild_id=guild, final_status="success",
                            created_at=now - timedelta(days=age),
                        ))
                    db.execute(insert(AgentStepEvent).values(
                        run_id="42-1", state="tools", step_index=1, guild_id=guild, prompt_version="test",
                        tool_name=f"tool-{guild}",
                    ))
                    db.execute(insert(Memory).values(
                        guild_id=guild, category="plan", summary="private text", user_id=7,
                        embedding=None, confidence=0.9, expires_at=now - timedelta(days=1),
                    ))
            engine.dispose()
            before = source.read_bytes()
            for url in (source, f"sqlite+aiosqlite:///{source}"):
                with self.subTest(url=url), inspection_connection(url) as db:
                    report = collect_snapshot(db, guild_id=42, hours=24, limit=10)
                    self.assertEqual([row["feedback_message_id"] for row in report["incidents"]], [42])
                    self.assertNotIn("private trace", str(report))
                    self.assertNotIn("private text", str(report))
                    self.assertEqual(report["run_summary"], [
                        dict(final_status="success", stop_reason=None, p50_ms=200, p90_ms=280, runs=2),
                    ])
                    self.assertEqual([row["tool_name"] for row in report["slow_run_steps"]], ["tool-42"])
                    self.assertEqual(len(report["memory_audit_candidates"]), 1)
                    self.assertEqual(report["memory_summary"][0]["missing_embedding"], 1)
                    full = collect_snapshot(db, guild_id=42, hours=24, limit=1, include_bundles=True)
                    self.assertEqual(full["incidents"][0]["bundle"], "private trace 42")
                    with self.assertRaises(OperationalError):
                        db.exec_driver_sql("DELETE FROM memories")
            self.assertEqual(source.read_bytes(), before)
            missing = source.with_name("missing.db")
            with self.assertRaises(FileNotFoundError), inspection_connection(missing):
                self.fail("Opened a nonexistent database")
            self.assertFalse(missing.exists())

    def test_report_is_private_and_cannot_escape_ignored_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / ".local/maintenance/report.json"
            write_snapshot({"incidents": []}, output, root=root)
            self.assertEqual(json.loads(output.read_text()), {"incidents": []})
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                write_snapshot({}, root / "public.json", root=root)
            outside = root / "outside"
            outside.mkdir()
            (output.parent / "escape").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                write_snapshot({}, output.parent / "escape/leak.json", root=root)


if __name__ == "__main__":
    unittest.main()
