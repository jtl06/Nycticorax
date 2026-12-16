"""Replay production timing only: no original chat, tool payload, or latency prediction."""
from unittest.mock import patch

import pytest

from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import ToolStatus
from tool_fakes import tool_outcome


@pytest.mark.parametrize("turns,spare", [((14936, 14913), 3.211), ((12489, 11503), 7.728)])
def test_deadline_replay(turns, spare):
    run = AgentRun(messages=[], started_at=100, model_turns=2)
    for ms in turns:
        run.add_step_record(state="model", feature="chat_reply", status="ok", latency_ms=ms)
    # At the observed start of the third tool-enabled call, the old loop still ran it.
    with patch("nycti.chat.run_state.time.perf_counter", return_value=137-spare):
        assert run.can_start_model_turn()
        assert not run.should_finalize_from_evidence()
        run.record_outcome(tool_outcome("1", "web", "{}", ToolStatus.OK, "evidence"))
        assert run.should_finalize_from_evidence()
        assert run.final_seconds_remaining() == pytest.approx(8 + spare)
    with patch("nycti.chat.run_state.time.perf_counter", return_value=110):
        assert not run.should_finalize_from_evidence()
