"""--rollback N: resume like -c without the last N messages, tool calls whole, once."""
import json
from unittest.mock import patch

import pytest

import agent
import checkpoint
from tests.test_continue_with_prompt import _mocks


def _u(t):
    return {"role": "user", "content": t}


def _call(*ids):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": i, "type": "function", "function": {"name": "exec_command", "arguments": "{}"}} for i in ids]}


def _res(i):
    return {"role": "tool", "tool_call_id": i, "name": "exec_command", "content": f"out {i}"}


def _hist():
    return [_u("one"), {"role": "assistant", "content": "1"}, _u("two"), _call("a", "b"), _res("a"), _res("b"),
            {"role": "assistant", "content": "2"}, _u("bad"), _u("continue")]


@pytest.mark.parametrize("n,left", [(1, 8), (2, 7), (3, 6), (4, 3), (5, 3), (6, 3), (7, 2), (9, 0), (50, 0)])
def test_the_cut_never_splits_a_tool_call_from_its_results(n, left):
    assert checkpoint.rollback_cut(_hist(), n) == left


def test_summary_positions_come_back_inside_the_history():
    h = _hist()
    state = {"text": "S", "up_to": 8, "_head": 8, "_cache_head": 8, "_pending": {"text": "p", "up_to": 9}}
    dropped, in_summary = checkpoint.rollback(h, state, 2)
    assert [m["content"] for m in dropped] == ["bad", "continue"] and len(h) == 7 and in_summary
    assert state == {"text": "S", "up_to": 7, "_head": 7}
    h, state = _hist(), {"text": "S", "up_to": 2, "_head": 3, "_cache_head": 3, "_pending": {"text": "p", "up_to": 4}}
    same = json.loads(json.dumps(state))
    assert checkpoint.rollback(h, state, 2)[1] is False and state == same


def test_nothing_left_changes_nothing():
    h, state = _hist(), {"text": "", "up_to": 5}
    assert checkpoint.rollback(h, state, 9) is None and h == _hist() and state["up_to"] == 5


def _session(tmp_path, monkeypatch, n, prompt=None):
    path = tmp_path / "conversation_checkpoint.json"
    path.write_text(json.dumps({"conversation_history": _hist(), "summary_state": {"text": "", "up_to": 0}, "turn": 3,
                                "restart": {"by": "command", "reason": "", "at": 5.0, "recent": [5.0]}}))
    monkeypatch.setattr(checkpoint, "CHECKPOINT_PATH", str(path))
    monkeypatch.setitem(agent._RESTART, "resumed", None)
    monkeypatch.setitem(agent._RESTART, "recent", [])
    monkeypatch.setattr(agent, "_LAST_EXIT", None)
    monkeypatch.chdir(tmp_path)
    before, seen, ms = path.read_text(), [], _mocks()
    started = [m.start() for m in ms]
    try:
        with patch("agent._main_backend") as main, patch("agent._summary_backend") as summ, \
                patch("agent.run_agent_single", side_effect=lambda h, *a, **k: seen.append([dict(m) for m in h]) or "done"), \
                patch("agent._AUTO_MODE", True):
            for b in (main, summ):
                b.health.return_value, b.detect_ctx_size.return_value = (True, "OK"), 32768
            agent.run_agent_interactive(initial_prompt=prompt, auto=True, continue_mode=True, rollback=n)
        said = [" ".join(map(str, c.args)) for c in started[2].call_args_list]
    finally:
        for m in ms:
            m.stop()
    return path, before, seen, said


def test_the_session_resumes_without_them_and_the_checkpoint_is_rewritten_and_backed_up(tmp_path, monkeypatch):
    path, before, seen, said = _session(tmp_path, monkeypatch, 2, "try this instead")
    # the prompt is sent even though the checkpoint was written by a /restart
    assert seen[0] == _hist()[:7] + [_u("try this instead")]
    assert (tmp_path / "conversation_checkpoint.before-rollback.json").read_text() == before
    assert json.loads(path.read_text())["conversation_history"][:7] == _hist()[:7]
    assert "bad" not in path.read_text()
    assert any("rolled back 2 messages" in s and "user: bad" in s for s in said)


def test_asking_for_everything_stops_without_a_change(tmp_path, monkeypatch):
    path, before, seen, said = _session(tmp_path, monkeypatch, 9)
    assert seen == [] and path.read_text() == before
    assert any("none would be left" in s for s in said)


def test_a_restart_does_not_roll_back_again():
    for given in (["--rollback", "3"], ["--rollback=3"], ["--roll", "3"]):
        assert agent._restart_argv(["agent.py", *given, "--no-tui"]) == ["agent.py", "-c", "--no-tui"]


def _main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["agent.py", *argv])
    with patch("agent.run_agent_interactive") as run:
        agent.main()
    return run.call_args.kwargs


def test_the_flag_implies_continue_and_is_checked(monkeypatch):
    kw = _main(monkeypatch, "--rollback", "3")
    assert kw["rollback"] == 3 and kw["continue_mode"] is True
    assert "rollback" not in _main(monkeypatch, "-c")
    for bad in (["--rollback", "-1"], ["--rollback", "2", "-r", "2"], ["--rollback", "x"]):
        with pytest.raises(SystemExit):
            _main(monkeypatch, *bad)
