"""A stopped first send identifies the setup phase that never reached inference.

Exercise the real setup/Stop path: the next benign input still runs once, while
the first one's timing names the blocked seam without recording either input.
"""
import asyncio
import logging

import pytest

from agent.stream_diag import TURN_TRACE, TurnTrace
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import _AGENT_PENDING_SENTINEL
from tests.gateway.test_preagent_setup_stop import _wedged_turn


@pytest.mark.asyncio
async def test_stopped_first_send_reports_its_setup_phase_and_next_send_runs(monkeypatch, caplog):
    trace = TurnTrace(session_id="synthetic-first-send")
    token = TURN_TRACE.set(trace)
    task = None
    try:
        runner, source, key, task, entered = _wedged_turn(monkeypatch, "600", "_persist_prompt_pins")
        await asyncio.wait_for(entered.wait(), 5)
        assert trace.notes.get("setup_phase") == "prompt_pins"

        with caplog.at_level(logging.INFO, logger="gateway.run"):
            await runner._interrupt_and_clear_session(
                key, source, interrupt_reason="stop", invalidation_reason="stop_command")
            assert await asyncio.wait_for(task, 15) is None

        ended = [r.getMessage() for r in caplog.records if "Pre-agent setup ended:" in r.getMessage()]
        assert len(ended) == 1
        assert "reason=stopped" in ended[0]
        assert "setup_phase=prompt_pins" in ended[0]
        assert "http_send=" not in ended[0]
        assert "prompt_pins_ms" in trace.notes

        async def ready_pins(*_args, **_kwargs):
            return None

        runs = []

        async def run_agent(**kwargs):
            runs.append(kwargs["message"])
            return {"final_response": "ready", "messages": [], "api_calls": 1}

        runner._persist_prompt_pins = ready_pins
        runner._run_agent = run_agent
        generation = runner._begin_session_run_generation(key)
        runner._session_state(key).turn.agent = _AGENT_PENDING_SENTINEL
        # The fixture deliberately omits post-run adapter bookkeeping; the
        # observable seam here is exactly one entry into the next agent turn.
        result = await asyncio.gather(asyncio.wait_for(runner._handle_message_with_agent(
            MessageEvent(text="synthetic follow-up", message_type=MessageType.TEXT,
                         source=source, message_id="synthetic-second-send"),
            source, key, generation), 15), return_exceptions=True)
        assert len(runs) == 1, result
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        TURN_TRACE.reset(token)
