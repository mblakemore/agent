"""The model's thinking is shown above the tool call or answer it led to, and is only shown:
it never becomes part of the reply or of what is sent back."""
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent  # noqa: E402
import callbacks  # noqa: E402

LONG = " ".join(f"word{i}" for i in range(300))


@pytest.fixture
def show(monkeypatch, capsys):
    def run(text, verbose=False, tty=True, columns=80):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty, raising=False)
        monkeypatch.setattr(callbacks.shutil, "get_terminal_size", lambda *a: os.terminal_size((columns, 24)))
        callbacks.TerminalCallbacks(verbose=verbose).on_thinking(text)
        return callbacks.theme.strip_ansi(capsys.readouterr().out).replace("\r", "").splitlines()
    return run


def test_short_thinking_is_shown_whole(show):
    assert show("Run ps,\nsorted by memory.\n") == ["  ✻ Run ps, sorted by memory."]


def test_long_thinking_is_cut_to_three_lines(show):
    out = show(LONG)
    assert len(out) == 4 and all(len(line) < 80 for line in out)
    shown = " ".join(line[4:] for line in out[:3])
    assert LONG.startswith(shown) and f"({len(LONG) - len(shown):,} more characters" in out[3]


def test_verbose_shows_all_of_it(show):
    assert " ".join(line[4:] for line in show(LONG, verbose=True)) == LONG


def test_a_pipe_gets_none_unless_verbose(show):
    assert show("Hm.", tty=False) == []
    assert show("Hm.", tty=False, verbose=True) == ["  ✻ Hm."]


def test_blank_and_control_characters(show):
    assert show(" \n ") == []
    assert show("a\x1b[2Jb\x07c") == ["  ✻ abc"]


def _d(**delta):
    return {"choices": [{"index": 0, "delta": delta}]}


CALL = _d(tool_calls=[{"index": 0, "id": "t1", "type": "function",
                       "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})}}])


@pytest.fixture
def events(monkeypatch, agent_loop_mocks):
    def run(*replies):
        seen, history = [], [{"role": "user", "content": "go"}]
        monkeypatch.setattr(agent, "_emit", lambda ev, *a: seen.append((ev, a[0] if a else None)))
        agent_loop_mocks.stub_tool("read_file", "contents")
        agent_loop_mocks.script(*replies)
        agent.run_agent_single(history, {"text": "", "up_to": 0}, [], logging.getLogger("t"))
        return [e for e in seen if e[0] in ("on_thinking", "on_tool_start", "on_stream_chunk")], history
    return run


def test_it_comes_before_the_tool_call_and_the_answer(events):
    seen, history = events([_d(reasoning_content="Look "), _d(reasoning_content="first."), CALL],
                           [_d(reasoning_content="Now answer."), _d(content="All "), _d(content="done.")])
    names = [n for n, _ in seen]
    assert names[:2] == ["on_thinking", "on_tool_start"] and names[2] == "on_thinking"
    assert [t for n, t in seen if n == "on_thinking"] == ["Look first.", "Now answer."]
    assert names.count("on_stream_chunk") >= 1 and names.index("on_stream_chunk") > 2
    assert "Look first" not in json.dumps(history) and "Now answer" not in json.dumps(history)


def test_it_can_be_turned_off(events, monkeypatch):
    monkeypatch.setitem(agent._config["preferences"], "show_thinking", False)
    seen, _ = events([_d(reasoning_content="Hm."), CALL])
    assert "on_thinking" not in [n for n, _ in seen]
