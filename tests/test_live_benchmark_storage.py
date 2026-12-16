from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest
from typing import Any, cast

from sqlalchemy import Table, UniqueConstraint, func, select
from db_fakes import DatabaseCase

from nycti.db.models import LiveBenchmarkAttemptRecord
from nycti.usage import prune_expired_live_benchmark_attempts
from nycti_benchmarks.storage import (
    FAILURE_ARTIFACT_BYTE_LIMIT,
    LIVE_BENCHMARK_RETENTION,
    LiveBenchmarkAttemptInput,
    build_live_benchmark_attempt_record,
    get_live_benchmark_failure_artifact,
    list_recent_live_benchmark_failures,
    save_live_benchmark_attempt,
    serialize_live_benchmark_failure_artifact,
)


class LiveBenchmarkStorageTests(DatabaseCase):
    async def _save(self, **overrides: Any) -> int:
        return await save_live_benchmark_attempt(self.database, attempt=_attempt(**overrides))

    async def _row(self, attempt_id: int) -> LiveBenchmarkAttemptRecord:
        async with self.database.session() as session:
            row = await session.get(LiveBenchmarkAttemptRecord, attempt_id)
        assert row is not None
        return row

    async def test_save_commits_complete_attempt_without_identity_columns(self) -> None:
        created_at = datetime.now(timezone.utc)
        row = await self._row(await self._save(created_at=created_at))

        expected = {
            "batch_id": "batch-1",
            "case_id": "short-current-answer",
            "status": "pass",
            "score": 4.0,
            "max_score": 4.0,
            "model": "economy-model",
            "provider": "openai",
            "profile": "quick",
            "prompt_tokens": 12,
            "completion_tokens": 8,
            "total_tokens": 20,
            "latency_ms": 321,
            "tools_called": ["web_search"],
            "failure_artifact_json": None,
        }
        self.assertEqual(expected, {name: getattr(row, name) for name in expected})
        self.assertEqual(_as_utc(row.expires_at), created_at + LIVE_BENCHMARK_RETENTION)
        column_names = {column.name for column in row.__table__.columns}
        self.assertFalse(column_names & {"guild_id", "channel_id", "user_id", "source_message_id"})

    async def test_failures_store_redacted_sanitized_trace_but_passes_do_not(self) -> None:
        diagnostic_messages = json.dumps(
            [
                {"type": "input_image", "image_url": "data:image/png;base64,abc"},
                {"type": "reasoning", "content": "private chain of thought"},
                {
                    "type": "output_text",
                    "text": "usable trace",
                    "previous_response_id": "resp_private",
                },
            ]
        )
        failed = await self._row(
            await self._save(
                status="FAIL",
                score=2,
                failed_checks=("called web_search",),
                error="Authorization: Bearer top.secret",
                failure_artifact={
                    "prompt": "Latest model? token=my-token",
                    "answer": "I do not know.",
                    "guild_id": 991,
                    "metrics": {
                        "channel_id": 992,
                        "provider_recovery_request_json": '{"password":"secret"}',
                        "chat_total_tokens": 20,
                        "_diagnostic_agent_steps_json": json.dumps(
                            [
                                {
                                    "provider": "deepinfra",
                                    "active_model": "DeepSeek-V4-Pro",
                                    "tool_name": "web",
                                    "user_id": 77,
                                }
                            ]
                        ),
                    },
                    "diagnostic_agent_messages_json": diagnostic_messages,
                    "responses_output_items": [{"encrypted_content": "opaque"}],
                    "hidden_reasoning": "do not retain",
                },
            )
        )
        passed = await self._row(
            await self._save(batch_id="batch-2", failure_artifact={"prompt": "must not be stored"})
        )

        assert failed.failure_artifact_json is not None
        payload = json.loads(failed.failure_artifact_json)
        rendered = failed.failure_artifact_json
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(payload["metrics"]["chat_total_tokens"], 20)
        steps = json.loads(payload["metrics"]["_diagnostic_agent_steps_json"])
        self.assertEqual("deepinfra", steps[0]["provider"])
        self.assertEqual("web", steps[0]["tool_name"])
        self.assertNotIn("user_id", steps[0])
        self.assertNotIn("guild_id", payload)
        self.assertNotIn("top.secret", failed.error or "")
        for secret in ("my-token", "private chain of thought", "data:image", "resp_private", "opaque"):
            self.assertNotIn(secret, rendered)
        messages = json.loads(payload["diagnostic_agent_messages_json"])
        self.assertIn("usable trace", json.dumps(messages))
        self.assertIsNone(passed.failure_artifact_json)

    async def test_failure_artifact_is_capped_and_remains_valid_json(self) -> None:
        noisy_metrics = {f"trace_{index}": "c" * 20_000 for index in range(100)}
        diagnostic_messages = json.dumps(
            [
                {
                    "role": "tool",
                    "name": "web",
                    "content": f"useful message trace {index} " + "m" * 20_000,
                }
                for index in range(96)
            ]
        )
        diagnostic_steps = json.dumps(
            [
                {
                    "step_index": index,
                    "provider": "deepinfra",
                    "tool_name": "web",
                    "status": "ok",
                    "details": "s" * 4_000,
                }
                for index in range(128)
            ]
        )
        tool_schemas = json.dumps(
            [{"name": f"tool_{index}", "description": "d" * 8_000} for index in range(64)]
        )
        rendered = serialize_live_benchmark_failure_artifact(
            {
                "prompt": "Short?",
                "answer": "a" * 180_000,
                "agent_trace": "b" * 180_000,
                "metrics": noisy_metrics,
                "diagnostic_agent_messages_json": diagnostic_messages,
                "diagnostic_agent_steps_json": diagnostic_steps,
                "tool_schemas_json": tool_schemas,
                "escaped": ("\U0001f989\n\t\\\"") * 80_000,
            }
        )

        self.assertLessEqual(len(rendered.encode("utf-8")), FAILURE_ARTIFACT_BYTE_LIMIT)
        payload = json.loads(rendered)
        self.assertTrue(payload.get("artifact_truncated"))
        trace_payload = payload.get("artifact", payload)
        self.assertIn("agent_trace", trace_payload)
        for field in (
            "diagnostic_agent_messages_json",
            "diagnostic_agent_steps_json",
            "tool_schemas_json",
        ):
            self.assertIn(field, trace_payload)
            self.assertIsInstance(json.loads(trace_payload[field]), (list, dict), field)

    async def test_recent_failure_listing_and_trace_lookup_are_bounded(self) -> None:
        now = datetime.now(timezone.utc)
        older_id = await self._save(
            batch_id="older",
            status="fail",
            created_at=now - timedelta(minutes=2),
            failure_artifact={"prompt": "Old?"},
        )
        newer_id = await self._save(
            batch_id="newer",
            status="error",
            created_at=now - timedelta(minutes=1),
            error="provider unavailable",
            failure_artifact={"prompt": "New?"},
        )
        await self._save(batch_id="passing", created_at=now)

        failures = await list_recent_live_benchmark_failures(self.database, limit=1, now=now)

        self.assertEqual([item.id for item in failures], [newer_id])
        self.assertEqual(failures[0].status, "error")
        self.assertEqual(failures[0].tools_called, ("web_search",))
        trace = await get_live_benchmark_failure_artifact(self.database, attempt_id=older_id, now=now)
        assert trace is not None
        self.assertEqual(json.loads(trace)["prompt"], "Old?")
        self.assertIsNone(
            await get_live_benchmark_failure_artifact(self.database, attempt_id=999_999, now=now)
        )

    async def test_prune_removes_only_expired_attempts(self) -> None:
        now = datetime.now(timezone.utc)
        await self._save(batch_id="expired", created_at=now - LIVE_BENCHMARK_RETENTION)
        await self._save(batch_id="retained", created_at=now)

        async with self.database.session() as session:
            deleted = await prune_expired_live_benchmark_attempts(session, now=now)
            await session.commit()

        self.assertEqual(deleted, 1)
        async with self.database.session() as session:
            count = await session.scalar(
                select(func.count()).select_from(LiveBenchmarkAttemptRecord)
            )
        self.assertEqual(count, 1)

    def test_invalid_status_attempt_index_and_nonfinite_scores_are_rejected(self) -> None:
        for overrides, error in (
            ({"status": "maybe"}, "status"),
            ({"attempt_index": 0}, "attempt_index"),
            ({"score": float("nan")}, "finite"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    build_live_benchmark_attempt_record(_attempt(**overrides))

    def test_table_has_idempotency_constraint_and_query_indexes(self) -> None:
        table = cast(Table, LiveBenchmarkAttemptRecord.__table__)
        unique_columns = {
            tuple(column.name for column in constraint.columns)
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        index_names = {index.name for index in table.indexes}

        self.assertIn(("batch_id", "case_id", "attempt_index"), unique_columns)
        for index_name in (
            "ix_live_benchmark_case_status_created",
            "ix_live_benchmark_status_created",
            "ix_live_benchmark_attempts_expires_at",
        ):
            self.assertIn(index_name, index_names)


def _attempt(**overrides: Any) -> LiveBenchmarkAttemptInput:
    values: dict[str, Any] = {
        "batch_id": "batch-1",
        "suite_version": "2026-07-10",
        "case_id": "short-current-answer",
        "attempt_index": 1,
        "mode": "fixtures",
        "status": "pass",
        "score": 4.0,
        "max_score": 4.0,
        "agent_run_id": "run-1",
        "model": "economy-model",
        "provider": "openai",
        "profile": "quick",
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "total_tokens": 20,
        "latency_ms": 321,
        "tools_called": ("web_search",),
        "created_at": datetime.now(timezone.utc),
    }
    values.update(overrides)
    return LiveBenchmarkAttemptInput(**values)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


if __name__ == "__main__":
    unittest.main()
