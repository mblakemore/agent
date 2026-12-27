"""Garbled tool calls are counted in the telemetry, by tool and outcome, without their content."""
import json
import logging
from unittest.mock import patch

import pytest

import agent
import telemetry
from tests.test_agent_loop import _setup_mock_config, create_mock_response

log = logging.getLogger("test_malformed_calls")


def _call(name, args, i=0):
    return {"index": i, "id": f"c{i}", "function": {"name": name, "arguments": args}}


def _run(calls, finish=None):
    first = create_mock_response(tool_calls=calls)
    if finish:
        end = {"choices": [{"delta": {}, "finish_reason": finish}]}
        first.iter_lines.return_value.insert(-1, f"data: {json.dumps(end)}".encode())
    seen = []
    with patch("agent._emit"), patch("agent._llm_request") as llm, patch("agent._config") as cfg, \
            patch.object(telemetry, "record_malformed_call", lambda *a: seen.append(a)), \
            patch.dict("agent.MAP_FN", {"search_files": lambda **k: "none", "exec_command": lambda **k: "ok"}):
        _setup_mock_config(cfg)
        llm.side_effect = [first] + [create_mock_response(content="Done.") for _ in range(8)]
        agent.run_agent_single([{"role": "user", "content": "go"}], {"text": "", "up_to": 0}, [], log)
    return seen


GOOD = _call("search_files", '{"pattern": "a"}')


@pytest.mark.parametrize("bad,expected", [
    (_call("search_files", '{"pattern": "b"', 1), ("search_files", "repaired")),
    (_call("search_files", "pattern b", 1), ("search_files", "dropped")),
    (_call("exec_command", '{"command=ls": 3}', 1), ("exec_command", "dropped")),
    (_call("search_files", '{"pattern": "<|tool_call|>"}', 1), ("search_files", "dropped")),
    (_call("my secret text", "pattern b", 1), ("unknown", "dropped")),
])
def test_each_garbled_call_counts_once(bad, expected):
    assert _run([GOOD, bad]) == [expected]


def test_a_good_call_does_not_count():
    assert _run([GOOD]) == []


def test_a_call_repaired_and_then_refused_counts_as_dropped_only():
    assert _run([GOOD, _call("exec_command", '{"cmd_x": 3', 1)]) == [("exec_command", "dropped")]


def test_a_call_cut_by_the_reply_limit():
    assert _run([GOOD, _call("search_files", '{"pattern": "b', 1)], "length") == [("search_files", "cut_off")]


def test_a_call_without_a_function_counts_as_unknown(monkeypatch):
    seen = []
    monkeypatch.setattr(telemetry, "record_malformed_call", lambda *a: seen.append(a))
    agent._count_malformed({"id": "c1"}, "dropped")
    assert seen == [("unknown", "dropped")]
