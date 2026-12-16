"""Inspect archived feedback. Only --clear opens a write connection, after successful display."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, delete, select
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from nycti.db.inspection import database_target, inspection_connection
from nycti.db.models import BadBotFeedbackRecord as Feedback


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="Existing SQLite file; otherwise use the configured database URL.")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--full", action="store_true", help="Include agent messages, schemas and traces.")
    parser.add_argument("--clear", action="store_true", help="Delete only the displayed rows.")
    args = parser.parse_args()
    source = args.database or os.getenv("DATABASE_URL")
    if not source:
        parser.error("Pass --database or configure DATABASE_URL.")
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be between 1 and 100")

    with inspection_connection(source) as connection:
        rows = connection.execute(select(
            Feedback.feedback_message_id, Feedback.created_at, Feedback.feedback_text, Feedback.bundle,
        ).order_by(Feedback.created_at.desc(), Feedback.feedback_message_id.desc()).limit(args.limit)).all()
    if not rows:
        print("No archived bad-bot feedback.")
        return
    for message_id, created_at, feedback, bundle in rows:
        if not args.full:
            bundle = bundle.partition("agent_messages_and_tool_results")[0].rstrip()
        print(f"---BAD-BOT-FEEDBACK---\nfeedback_message_id: {message_id}\ncreated_at: {created_at.isoformat()}"
              f"\nfeedback: {feedback}\n{bundle}")

    if args.clear:
        sys.stdout.flush()
        target = database_target(source)
        url = URL.create("sqlite", database=str(target))
        with create_engine(url, poolclass=NullPool).begin() as connection:
            result = connection.execute(delete(Feedback).where(Feedback.feedback_message_id.in_([r[0] for r in rows])))
        print(f"Cleared {result.rowcount} reviewed row(s).")


if __name__ == "__main__":
    main()
