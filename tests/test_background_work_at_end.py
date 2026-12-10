"""A headless run's final answer while background subagents/sessions still run: they die with
the process, so the model is told once and gets one more turn to wait() or finish."""
import json
from unittest.mock import MagicMock, patch

import agent as _agent
from agent import run_agent_single


def _resp(content):
    r = MagicMock()
    r.status_code = 200
    r.iter_lines.return_value = [
        f"data: {json.dumps({'choices': [{'delta': {'content': content}}]})}".encode(), b"data: [DONE]"]
    return r


_BG = [("sub-1", "sub-1 (subagent, running, 3 min) `second pass`")]


def _notes(history):
    return [m for m in history if m.get("role") == "user"
            and "background job(s) you started are still running" in str(m.get("content"))]


@patch("agent._emit")
@patch("agent._llm_request")
def test_headless_final_answer_with_a_live_subagent_gets_one_more_turn(mock_llm, _emit):
    mock_llm.side_effect = [_resp("report written"), _resp("final: done without it"), _resp("x")]
    history = [{"role": "user", "content": "review"}]
    with patch("agent._AUTO_MODE", True), patch("agent._NUDGE_ENABLED", False), \
            patch("agent._live_background_work", return_value=_BG):
        run_agent_single(history, {"text": "", "up_to": 0}, [], MagicMock())
    notes = _notes(history)
    assert len(notes) == 1, "said once for the same running set, not a loop"
    assert notes[0]["content"].startswith(_agent._RUNTIME_NOTE_HEAD)
    assert 'wait(all_of=["sub-1"])' in notes[0]["content"]
    assert mock_llm.call_count == 2
    assert history[-1]["content"] == "final: done without it"


@patch("agent._emit")
@patch("agent._llm_request")
def test_interactive_turns_are_untouched(mock_llm, _emit):
    """Interactively the process outlives the turn, so the job keeps running: no note."""
    mock_llm.side_effect = [_resp("answer")]
    history = [{"role": "user", "content": "q"}]
    with patch("agent._AUTO_MODE", False), patch("agent._NUDGE_ENABLED", False), \
            patch("agent._live_background_work", return_value=_BG):
        run_agent_single(history, {"text": "", "up_to": 0}, [], MagicMock())
    assert not _notes(history) and mock_llm.call_count == 1


@patch("agent._emit")
@patch("agent._llm_request")
def test_nothing_running_nothing_said(mock_llm, _emit):
    mock_llm.side_effect = [_resp("answer")]
    history = [{"role": "user", "content": "q"}]
    with patch("agent._AUTO_MODE", True), patch("agent._NUDGE_ENABLED", False), \
            patch("agent._live_background_work", return_value=[]):
        run_agent_single(history, {"text": "", "up_to": 0}, [], MagicMock())
    assert not _notes(history) and mock_llm.call_count == 1


def test_live_background_work_reads_the_bus():
    src = MagicMock(id="sub-9", kind="subagent")
    src.describe.return_value = "sub-9 (subagent, running, 0 min)"
    mon = MagicMock(id="mon-1", kind="monitor")
    with patch("monitor_bus.list_sources", return_value=[src, mon]):
        assert _agent._live_background_work() == [("sub-9", "sub-9 (subagent, running, 0 min)")]
